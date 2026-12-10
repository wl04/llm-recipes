"""Plan and execute preparation for one effective recipe selection."""

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path

import doctor
from build_runtime import BuildPlan, execute_build, plan_build, run_guarded_build
from launcher import Recipe, gpu_groups, instance_name, resolve_launch_options
from lifecycle_locks import data_guard, file_guard
from model_artifacts import artifact_path, sha256, strata_weight_sources
from paths import runtime_prefix
from preparation_commands import PreparationTarget, comfyui_command, exl3_command, strata_command
from preparation_jobs import (
    JobRecord,
    PreparationJournal,
    PreparationSelection,
    cancellation_requested,
    capture_selection,
    create_job,
)
from preparation_recovery import (
    confirm_container_stopped,
    container_name,
    require_no_interrupted_jobs,
)
from preparation_runner import StageCancelled, run_stage
from prepare_comfyui_models import (
    Checkpoint,
    load_smoke_checkpoint,
    load_workflow,
    verify_checkpoint,
)
from readiness import inspect_recipe

SCRIPTS = Path(__file__).resolve().parent


@dataclass(frozen=True)
class PreparationStep:
    name: str
    network: bool = False
    gpu: bool = False
    peak_bytes: int | None = None


@dataclass(frozen=True)
class RecipePreparationPlan:
    recipe: Recipe
    selection: PreparationSelection
    image_id: str | None
    build: BuildPlan | None
    stages: tuple[PreparationStep, ...]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    missing_assets: tuple[Path, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "selection": asdict(self.selection),
            "image_id": self.image_id,
            "build_fingerprint": self.build.fingerprint if self.build else None,
            "stages": [asdict(stage) for stage in self.stages],
            "blockers": self.blockers,
            "warnings": self.warnings,
        }


def _checkpoints(recipe: Recipe, asset: str) -> tuple[Path, list[Checkpoint]]:
    if asset == "smoke":
        lock = recipe.directory / "config/models.lock.json"
        return lock, [load_smoke_checkpoint(recipe.directory)]
    if not asset.startswith("workflow:"):
        raise ValueError("Invalid ComfyUI asset selection")
    workflow = instance_name(asset.removeprefix("workflow:"))
    lock = recipe.directory / "config/workflows" / f"{workflow}.lock.json"
    return lock, load_workflow(lock)


def _model_check(recipe: Recipe, models: Path) -> None:
    finding = doctor.check_prepared(recipe, models)
    if finding.status != "PASS":
        raise ValueError(finding.detail)


def _download_check(recipe: Recipe, models: Path, *, source: bool) -> None:
    _model_check(replace(recipe, draft="off"), models)
    if source:
        lock = doctor.read_json(recipe.directory / "config/models.lock.json")
        draft = lock["draft"]
        directory = artifact_path(models / recipe.data_subpath, draft["directory"])
        receipt = doctor.read_json(artifact_path(directory, "prepared.json"))
        checksums = receipt.get("sha256", {})
        if receipt.get("source") != draft or set(checksums) != set(draft["files"]):
            raise ValueError(f"Source draft receipt differs from the lock: {directory}")
        for file in draft["files"]:
            doctor.require_file(artifact_path(directory, file))


def _verify_downloads(recipe: Recipe, models: Path, *, source: bool) -> None:
    _download_check(recipe, models, source=source)
    lock = doctor.read_json(recipe.directory / "config/models.lock.json")
    root = models / recipe.data_subpath
    for spec in (lock["target"], lock["draft"]) if source else (lock["target"],):
        folder = artifact_path(root, spec["directory"])
        receipt = doctor.read_json(artifact_path(folder, "prepared.json"))
        for file in spec["files"]:
            path = artifact_path(folder, file)
            if sha256(path) != receipt["sha256"].get(file):
                raise ValueError(f"Model checksum differs from the preparation receipt: {path}")


def _pinned_inputs(recipe: Recipe) -> set[Path]:
    return {
        *SCRIPTS.glob("*.py"),
        recipe.runtime_directory / "runtime.json",
        recipe.runtime_directory / "container/versions.lock.json",
        *(
            path
            for path in (recipe.directory / "config").rglob("*")
            if path.is_file() or path.is_symlink()
        ),
        *(
            path
            for path in (recipe.runtime_source / "scripts").rglob("*")
            if "__pycache__" not in path.parts and (path.is_file() or path.is_symlink())
        ),
    }


def plan_recipe_preparation(
    recipe: Recipe,
    models: Path,
    *,
    context: int | None = None,
    draft: str | None = None,
    vision: str | None = None,
    asset: str | None = None,
) -> RecipePreparationPlan:
    """Observe the pinned work without creating directories, downloading, or running containers."""
    models = models.expanduser().resolve()
    options = resolve_launch_options(
        recipe,
        models=models,
        logs=models / "logs" / recipe.name,
        name=recipe.name,
        context=context,
        draft=draft,
        vision=vision,
    )
    recipe = replace(recipe, context=options.context, draft=options.draft, vision=options.vision)
    if asset is not None and recipe.adapter != "comfyui":
        raise ValueError("Workflow and smoke assets require a ComfyUI recipe")
    findings = inspect_recipe(recipe, models).findings if asset is None else ()
    blockers: list[str] = []
    warnings: list[str] = []
    missing_assets: list[Path] = []
    stages: list[PreparationStep] = []
    build = None
    image_id = None
    inputs = _pinned_inputs(recipe)
    for finding in findings:
        if finding.id == "image" and finding.status == "ready":
            if re.fullmatch(r"sha256:[a-f0-9]{64}", finding.detail):
                image_id = finding.detail
                _check_provenance(recipe, image_id, blockers, warnings)
            else:
                blockers.append("Docker did not report a valid immutable image ID")
        elif finding.id == "image" and finding.status == "needs-preparation":
            descriptor = doctor.read_json(recipe.runtime_directory / "runtime.json")
            if recipe.image != descriptor.get("image") or recipe.image.startswith("sha256:"):
                blockers.append("The selected image override has no corresponding pinned build")
            else:
                build = plan_build(
                    recipe.runtime_source, recipe.runtime_directory, image=recipe.image
                )
                inputs.update(item.source for item in build.inputs if not item.directory)
                stages.append(PreparationStep("build", network=True))
        elif finding.required and finding.status in {"blocked", "unknown"}:
            blockers.append(f"{finding.id}: {finding.detail}")
        elif finding.id == "models" and finding.status == "needs-preparation":
            if recipe.adapter == "strata":
                model_lock = doctor.read_json(recipe.directory / "config/models.lock.json")
                try:
                    missing_assets.extend(
                        path
                        for path, _ in strata_weight_sources(
                            models / recipe.data_subpath,
                            model_lock,
                            model_lock.get("projector"),
                            use_vision=recipe.vision != "off",
                        )
                        if not path.exists()
                    )
                except (OSError, ValueError, KeyError, TypeError) as error:
                    blockers.append(str(error))
                stages.append(
                    PreparationStep("models", network=bool(missing_assets or recipe.draft == "on"))
                )
            elif recipe.adapter == "tabbyapi":
                source = (
                    recipe.draft == "on"
                    and doctor.check_exl3_draft(recipe, models).status != "PASS"
                )
                try:
                    _download_check(recipe, models, source=source)
                except OSError, ValueError, KeyError, TypeError:
                    stages.append(PreparationStep("download", network=True))
                if source:
                    stages.append(PreparationStep("convert", gpu=True))
    if asset is not None:
        lock, checkpoints = _checkpoints(recipe, asset)
        inputs.add(lock)
        missing_bytes = 0
        for checkpoint in checkpoints:
            try:
                path = checkpoint.path(models)
                try:
                    verify_checkpoint(checkpoint, path)
                except FileNotFoundError:
                    missing_assets.append(path)
                    missing_bytes += checkpoint.size_bytes
            except (OSError, ValueError) as error:
                blockers.append(str(error))
        if missing_bytes:
            stages.append(PreparationStep("assets", network=True, peak_bytes=missing_bytes))
    selection = capture_selection(
        recipe,
        models,
        scripts=SCRIPTS,
        inputs=tuple(inputs),
        assets=() if asset is None else (asset,),
    )
    return RecipePreparationPlan(
        recipe,
        selection,
        image_id,
        build,
        tuple(stages),
        tuple(blockers),
        tuple(warnings),
        tuple(missing_assets),
    )


def _build_label(image: str) -> str | None:
    template = '{{with .Config.Labels}}{{index . "io.llm-recipes.build-inputs"}}{{end}}'
    result = doctor.inspect_command(
        "Image build label",
        ["image", "inspect", image, "--format", template],
        "Check Docker access.",
    )
    return result.detail or None if result.status == "PASS" else None


def _check_provenance(
    recipe: Recipe, identity: str, blockers: list[str], warnings: list[str]
) -> None:
    label = _build_label(identity)
    if label is None:
        warnings.append(
            "The local image identity is known; managed build provenance is unverified."
        )
        return
    try:
        pinned = plan_build(recipe.runtime_source, recipe.runtime_directory, image=recipe.image)
    except (OSError, ValueError) as error:
        blockers.append(f"Cannot validate managed image provenance: {error}")
        return
    if label != pinned.fingerprint:
        blockers.append(
            "The managed image build fingerprint differs from the selected runtime inputs."
        )


def _docker_image_id(image: str) -> str:
    result = doctor.inspect_command(
        "Image",
        ["image", "inspect", image, "--format", "{{.Id}}"],
        "Check Docker access or use preparation.",
    )
    if result.status != "PASS" or not re.fullmatch(r"sha256:[a-f0-9]{64}", result.detail):
        raise ValueError(result.detail)
    return result.detail


def _require_image_id(image: str, identity: str) -> None:
    if _docker_image_id(image) != identity:
        raise ValueError("Selected image identity changed; preview preparation again")


def _build_image(
    plan: BuildPlan,
    job: PreparationJournal,
    prefix: Path,
    guards: tuple[int, ...],
    progress: Callable[[str], None] | None,
) -> str:
    def noninteractive(command: list[str]) -> list[str]:
        return ["sudo", "-n", *command[1:]]

    def check_cancel() -> None:
        if cancellation_requested(job.directory):
            job.finish_interrupted(
                execution_stopped=True, cancelled=True, detail="Build cancelled before publication"
            )
            raise StageCancelled("Build cancelled before publication")

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        if command[2] != "build":
            check_cancel()
            return run_guarded_build(noninteractive(command), pass_fds=(*guards, *pass_fds))
        run_stage(
            job,
            "build",
            tuple(noninteractive(command)),
            verify=None,
            confirm_stopped=lambda: None,
            guards=(*guards, *pass_fds),
            progress=progress,
        )
        return 0

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            noninteractive(command), capture_output=True, text=True, timeout=20, check=False
        )

    try:
        details = execute_build(plan, run=run, capture=capture, prefix=prefix)
        image = str(details["image_id"])
        job.verify_stage("build", partial(_require_image_id, plan.image, image))
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        stage = job.record.stages[0].state
        if stage == "pending":
            job.finish_interrupted(execution_stopped=True, cancelled=False, detail=str(error))
        elif stage == "awaiting-verification":
            job.fail_stage("build", str(error) or "Build publication interrupted")
        raise
    return image


def _prepare_artifacts(
    plan: RecipePreparationPlan,
    step: PreparationStep,
    image: str,
    job: PreparationJournal,
    guards: tuple[int, int],
    progress: Callable[[str], None] | None,
) -> None:
    recipe, selection = plan.recipe, plan.selection
    models = Path(selection.models)
    target = PreparationTarget(recipe.directory, recipe.runtime_source, models, SCRIPTS, image)
    name = container_name(job.record.identifier, step.name)
    operation = f"{job.record.identifier}-{step.name}"
    verify: Callable[[], None] = partial(_model_check, recipe, models)
    container: str | None = name
    if step.name == "assets":
        [asset] = selection.assets
        _, checkpoints = _checkpoints(recipe, asset)

        def verify_assets() -> None:
            for checkpoint in checkpoints:
                verify_checkpoint(checkpoint, checkpoint.path(models))

        verify = verify_assets
        command = comfyui_command(
            target,
            smoke=asset == "smoke",
            workflow=None if asset == "smoke" else asset.removeprefix("workflow:"),
            data_descriptor=guards[1],
        )
        container = None
    elif step.name == "models":
        artifact_path(models, ".cache").mkdir(exist_ok=True)
        command = strata_command(
            target,
            uid=os.getuid(),
            gid=os.getgid(),
            operation_id=operation,
            noninteractive=True,
            use_draft=recipe.draft == "on",
            use_vision=recipe.vision != "off",
            approved_downloads=tuple(
                path.relative_to(models).as_posix() for path in plan.missing_assets
            ),
        )
    else:
        use_draft = any(item.name == "convert" for item in plan.stages)
        if step.gpu and not any(item.name == "download" for item in plan.stages):
            _verify_downloads(recipe, models, source=False)
        command = exl3_command(
            target,
            "quantize-draft" if step.gpu else "download",
            uid=os.getuid(),
            gid=os.getgid(),
            groups=gpu_groups() if step.gpu else None,
            use_draft=use_draft,
            operation_id=operation,
            noninteractive=True,
        )
        if not step.gpu:
            verify = partial(_verify_downloads, recipe, models, source=use_draft)

    def confirm_stopped() -> None:
        if container is not None:
            confirm_container_stopped(recipe.name, container)

    run_stage(
        job,
        step.name,
        tuple(command),
        verify=verify,
        confirm_stopped=confirm_stopped,
        guards=guards,
        progress=progress,
        container=container,
    )


def prepare_recipe(
    plan: RecipePreparationPlan,
    *,
    prefix: Path | None = None,
    progress: Callable[[str], None] | None = None,
    started: Callable[[Path], None] | None = None,
) -> tuple[JobRecord | None, str]:
    """Execute only the approved plan; do not start a service."""
    if plan.blockers:
        raise ValueError("Preparation is blocked: " + "; ".join(plan.blockers))
    prefix = (prefix or runtime_prefix()).expanduser().resolve()
    models = Path(plan.selection.models)
    with (
        file_guard(prefix / ".install.lock", exclusive=False) as installation,
        data_guard(models, exclusive=True) as data,
    ):
        require_no_interrupted_jobs(prefix, models)
        current = plan_recipe_preparation(
            plan.recipe, models, asset=next(iter(plan.selection.assets), None)
        )
        if current != plan:
            raise ValueError("Preparation plan changed; preview it again")
        if not plan.stages:
            return None, inspect_recipe(plan.recipe, models).state
        names = tuple(stage.name for stage in plan.stages)
        with create_job(prefix, plan.selection, names) as job:
            if started is not None:
                started(job.directory)
            image = plan.image_id
            guards = (installation, data)
            for step in plan.stages:
                if step.name == "build" and plan.build is not None:
                    image = _build_image(plan.build, job, prefix, guards, progress)
                elif step.name == "assets":
                    _prepare_artifacts(plan, step, plan.recipe.image, job, guards, progress)
                else:
                    if image is None:
                        raise ValueError("Preparation lacks a verified selected image identity")
                    _require_image_id(plan.recipe.image, image)
                    _prepare_artifacts(plan, step, image, job, guards, progress)
            return job.record, inspect_recipe(plan.recipe, models).state
