"""Plan and execute preparation for one effective recipe selection."""

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path

import doctor
from build_runtime import (
    BuildPlan,
    PinnedImageDecision,
    TrackedBuild,
    classify_pinned_labels,
    execute_build,
    inspect_pinned_image,
    plan_build,
    verify_pinned_image,
)
from exl3_artifacts import (
    check_source_preparation,
    conversion_path,
    create_writable_paths,
    inspect_source,
    recipe_prepared_root,
    source_path,
)
from launcher import (
    Recipe,
    gpu_groups,
    instance_name,
    refresh_selected_recipe,
    require_selected_root,
    resolve_launch_options,
    select_image,
)
from lifecycle_locks import data_guard, file_guard
from model_artifacts import artifact_path, strata_mtp_cache, strata_weight_sources
from paths import create_managed_directory, runtime_prefix
from pinned_docker import PinnedBuildDocker, PinnedDockerTarget
from preparation_commands import (
    PreparationTarget,
    comfyui_command,
    exl3_command,
    strata_command,
)
from preparation_jobs import (
    JobRecord,
    PinnedBuildRecord,
    PreparationJournal,
    PreparationSelection,
    ProcessIdentity,
    cancellation_requested,
    capture_selection,
    check_publication_result,
    create_job,
    snapshot_source_input,
    verify_selection,
)
from preparation_recovery import (
    confirm_build_stopped,
    confirm_container_stopped,
    container_name,
    require_no_interrupted_jobs,
)
from preparation_runner import StageCancelled, StageFailed, run_stage, run_waited_command
from prepare_comfyui_models import (
    Checkpoint,
    load_smoke_checkpoint,
    load_workflow,
    verify_checkpoint,
    verify_checkpoint_for_use,
)
from radiance_models import LOCK_PATH, load_model, model_requires_download
from readiness import inspect_recipe
from runtime_selection import runtime_input_files, selection_path

SCRIPTS = Path(__file__).resolve().parent


@dataclass(frozen=True)
class PreparationStep:
    name: str
    network: bool = False
    gpu: bool = False
    peak_bytes: int | None = None
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecipePreparationPlan:
    recipe: Recipe
    selection: PreparationSelection
    image_id: str | None
    build: BuildPlan | None
    stages: tuple[PreparationStep, ...]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    build_target: PinnedDockerTarget | None = None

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


def _asset_lock(recipe: Recipe, asset: str) -> Path:
    if asset == "smoke":
        return recipe.directory / "config/models.lock.json"
    if not asset.startswith("workflow:"):
        raise ValueError("Invalid ComfyUI asset selection")
    workflow = instance_name(asset.removeprefix("workflow:"))
    return recipe.directory / "config/workflows" / f"{workflow}.lock.json"


def _approved_checkpoints(
    recipe: Recipe, asset: str, selection: PreparationSelection
) -> tuple[str, list[Checkpoint]]:
    lock = _asset_lock(recipe, asset)
    approved = next((item for item in selection.inputs if item.path == str(lock)), None)
    if approved is None:
        raise ValueError(f"Missing approved ComfyUI lock: {lock}")
    if asset == "smoke":
        return approved.sha256, [
            load_smoke_checkpoint(recipe.directory, lock_sha256=approved.sha256)
        ]
    return approved.sha256, load_workflow(lock, lock_sha256=approved.sha256)


def _model_check(recipe: Recipe, models: Path) -> None:
    finding = doctor.check_prepared(recipe, models)
    if finding.status != "PASS":
        raise ValueError(finding.detail)


def _verify_downloads(recipe: Recipe, models: Path, *, source: bool) -> None:
    lock = doctor.read_json(recipe.directory / "config/models.lock.json")
    prepared = recipe_prepared_root(
        models / recipe.data_subpath, recipe.runtime, recipe.runtime_directory.name
    )
    for spec in (lock["target"], lock["draft"]) if source else (lock["target"],):
        check_source_preparation(models, prepared, spec)


def _exl3_steps(recipe: Recipe, models: Path) -> tuple[list[PreparationStep], str]:
    lock_path = recipe.directory / "config/models.lock.json"
    try:
        content = lock_path.read_bytes()
        lock = json.loads(content)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read EXL3 model lock {lock_path}: {error}") from error
    prepared = recipe_prepared_root(
        models / recipe.data_subpath, recipe.runtime, recipe.runtime_directory.name
    )
    convert = False
    if recipe.draft == "on":
        draft = doctor.check_exl3_draft(recipe, models)
        if draft.status != "PASS":
            if conversion_path(prepared, lock).exists():
                raise ValueError(draft.detail)
            convert = True
    specs = (lock["target"], lock["draft"]) if convert else (lock["target"],)
    missing: list[str] = []
    for spec in specs:
        folder = source_path(models, spec)
        _, absent = inspect_source(folder, spec, verify=False, allow_missing=True)
        missing.extend(f"{folder.name}/{name}" for name in absent)
    stages = []
    target = doctor.check_prepared(replace(recipe, draft="off"), models)
    if missing or target.status != "PASS":
        stages.append(PreparationStep("download", network=bool(missing), files=tuple(missing)))
    if convert:
        stages.append(PreparationStep("convert", gpu=True))
    return stages, hashlib.sha256(content).hexdigest()


def _selected_model_lock_sha256(selection: PreparationSelection) -> str:
    lock_path = Path(selection.recipe_directory) / LOCK_PATH
    for source in selection.inputs:
        if source.path == str(lock_path):
            return source.sha256
    raise ValueError(f"Model lock was not approved: {lock_path}")


def _pinned_inputs(recipe: Recipe) -> set[Path]:
    inputs = {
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
    if recipe.selection is not None:
        app = recipe.directory.parents[1]
        inputs.update(runtime_input_files(recipe.runtime_directory, recipe.runtime_source))
        inputs.update((app / "VERSION", selection_path(app.parent, recipe.name)))
    return inputs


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
    require_selected_root(recipe, models)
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
    stages: list[PreparationStep] = []
    build = None
    build_target = None
    image_id = None
    inputs = _pinned_inputs(recipe)
    model_lock_sha256 = None
    for finding in findings:
        if finding.id == "image" and finding.status == "ready":
            if re.fullmatch(r"sha256:[a-f0-9]{64}", finding.detail):
                image_id = finding.detail
                if recipe.adapter != "radiance":
                    _check_provenance(recipe, image_id, blockers, warnings)
            else:
                blockers.append("Docker did not report a valid immutable image ID")
        elif finding.id == "image" and finding.status == "needs-preparation":
            descriptor = doctor.read_json(recipe.runtime_directory / "runtime.json")
            if (
                recipe.selection is not None
                or recipe.image_override is not None
                or recipe.image != descriptor.get("image")
                or recipe.image.startswith("sha256:")
            ):
                blockers.append("The selected image override has no corresponding pinned build")
            else:
                build = plan_build(
                    recipe.runtime_source, recipe.runtime_directory, image=recipe.image
                )
                inputs.update(item.source for item in build.inputs if not item.directory)
                try:
                    build_target = PinnedDockerTarget.current()
                    decision = inspect_pinned_image(
                        build, capture=PinnedBuildDocker(build_target).capture
                    )
                    build_target.verify_current()
                    if decision.status != "missing":
                        blockers.append(f"Cannot confirm the missing pinned tag: {decision.detail}")
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    blockers.append(f"Cannot review the Docker daemon: {error}")
                stages.append(PreparationStep("build", network=True))
        elif finding.required and finding.status in {"blocked", "unknown"}:
            blockers.append(f"{finding.id}: {finding.detail}")
        elif finding.id == "models" and finding.status == "needs-preparation":
            if recipe.adapter == "radiance":
                try:
                    model = load_model(recipe.directory)
                    model_lock_sha256 = model.lock_sha256
                    download = model_requires_download(model, models)
                    stages.append(
                        PreparationStep(
                            "radiance-model",
                            network=download,
                            peak_bytes=model.size_bytes if download else None,
                            files=(model.relative_path.as_posix(),) if download else (),
                        )
                    )
                except (OSError, ValueError) as error:
                    blockers.append(str(error))
            elif recipe.adapter == "strata":
                missing_sources: list[str] = []
                try:
                    model_content = (recipe.directory / "config/models.lock.json").read_bytes()
                    model_lock = json.loads(model_content)
                    model_lock_sha256 = hashlib.sha256(model_content).hexdigest()
                    missing_sources.extend(
                        path.relative_to(models).as_posix()
                        for path, _ in strata_weight_sources(
                            models / recipe.data_subpath,
                            model_lock,
                            model_lock.get("projector"),
                            use_vision=recipe.vision != "off",
                        )
                        if not path.exists()
                    )
                    if recipe.draft == "on":
                        mtp = model_lock["mtp"]
                        cache = strata_mtp_cache(models, mtp["repository"], mtp["revision"])
                        if not cache.exists():
                            missing_sources.append(cache.relative_to(models).as_posix())
                except (OSError, ValueError, KeyError, TypeError) as error:
                    blockers.append(str(error))
                stages.append(
                    PreparationStep(
                        "models", network=bool(missing_sources), files=tuple(missing_sources)
                    )
                )
            elif recipe.adapter == "tabbyapi":
                try:
                    exl3_steps, model_lock_sha256 = _exl3_steps(recipe, models)
                    stages.extend(exl3_steps)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    blockers.append(str(error))
    if asset is not None:
        inputs.add(_asset_lock(recipe, asset))
    selection = capture_selection(
        recipe,
        models,
        scripts=SCRIPTS,
        inputs=tuple(inputs),
        assets=() if asset is None else (asset,),
    )
    if asset is not None:
        _, checkpoints = _approved_checkpoints(recipe, asset, selection)
        missing_bytes = 0
        missing_files: list[str] = []
        for checkpoint in checkpoints:
            try:
                path = checkpoint.path(models)
                try:
                    verify_checkpoint(checkpoint, path)
                except FileNotFoundError:
                    missing_files.append(path.relative_to(models).as_posix())
                    missing_bytes += checkpoint.size_bytes
            except (OSError, ValueError) as error:
                blockers.append(str(error))
        if missing_bytes:
            stages.append(
                PreparationStep(
                    "assets", network=True, peak_bytes=missing_bytes, files=tuple(missing_files)
                )
            )
    if model_lock_sha256 is not None and model_lock_sha256 != _selected_model_lock_sha256(
        selection
    ):
        raise ValueError("Model lock changed while planning; preview preparation again")
    return RecipePreparationPlan(
        recipe,
        selection,
        image_id,
        build,
        tuple(stages),
        tuple(blockers),
        tuple(warnings),
        build_target,
    )


def _build_labels(image: str) -> object:
    result = doctor.inspect_command(
        "Image build labels",
        ["image", "inspect", image, "--format", "{{json .Config.Labels}}"],
        "Check Docker access.",
    )
    if result.status != "PASS":
        raise ValueError(f"Cannot inspect managed build provenance: {result.detail}")
    try:
        return json.loads(result.detail)
    except json.JSONDecodeError as error:
        raise ValueError("Docker reported unreadable image labels") from error


def _check_provenance(
    recipe: Recipe, identity: str, blockers: list[str], warnings: list[str]
) -> None:
    try:
        labels = _build_labels(identity)
    except ValueError as error:
        blockers.append(str(error))
        return
    override = recipe.selection is not None or recipe.image_override is not None
    build_plan = partial(
        plan_build,
        recipe.runtime_source,
        recipe.runtime_directory,
        image=None if recipe.selection is not None else recipe.image,
    )
    try:
        decision = classify_pinned_labels(identity, labels, build_plan, require_target=not override)
    except (OSError, ValueError) as error:
        blockers.append(f"Cannot validate managed image provenance: {error}")
        return
    if decision.status == "unverified":
        warnings.append(
            "The local image identity is known; managed build provenance is unverified."
        )
    elif decision.status != "available":
        blockers.append(decision.detail)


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
    target: PinnedDockerTarget,
    decision: PinnedImageDecision,
    job: PreparationJournal,
    prefix: Path,
    guards: tuple[int, ...],
    progress: Callable[[str], None] | None,
) -> str:
    docker = PinnedBuildDocker(target)

    def check_scope() -> None:
        if cancellation_requested(job.directory):
            raise ValueError("Cancellation requested before image publication")
        verify_selection(job.record.selection)
        target.verify_current()

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        name, argv = docker.command(command, job.directory)
        if name == "build":
            job.begin_stage(name)
        job.log_path(name)

        def record_process(identity: ProcessIdentity) -> None:
            if name == "build":
                job.record_process(name, identity)
            else:
                job.record_pinned_build(publish_worker=identity)

        _, code = run_waited_command(
            job.directory, name, argv, record_process, (*guards, *pass_fds, job.writer), progress
        )
        if code is None:
            raise ValueError(f"Pinned runtime {name} did not start")
        if name == "build":
            job.record_exit(name, code)
        else:
            check_publication_result(job.directory, target, command, code)
        if code != 0:
            raise StageFailed(name, code)
        return code

    try:
        details = execute_build(
            plan,
            missing_only=True,
            prefix=prefix,
            reviewed_image=decision,
            verify_installation=check_scope,
            tracked=TrackedBuild(
                job.directory,
                docker.require_direct_access,
                target.verify_current,
                docker.retire_temporary_image,
                lambda identity: job.record_pinned_build(built_image=identity),
                lambda identity: job.record_pinned_build(published_image=identity),
            ),
            run=run,
            capture=docker.capture,
        )
        image = str(details["image_id"])

        def verify() -> None:
            target.verify_current()
            verify_pinned_image(plan, plan.image, image, docker.capture)
            target.verify_current()

        if details.get("reused") is True:
            job.record_reused_build(image, verify)
        else:
            job.verify_stage("build", verify)
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        stage = job.record.stages[0]
        cancelled = cancellation_requested(job.directory)
        detail = str(error) or "Interrupted image preparation"
        for note in getattr(error, "__notes__", ()):
            detail += f"\n{note}"
        try:
            confirm_build_stopped(job.directory, job.record, stage)
        except (OSError, ValueError, subprocess.SubprocessError) as unconfirmed:
            detail += f"\n{unconfirmed}"
            stopped = False
        else:
            stopped = True
        job.finish_interrupted(execution_stopped=stopped, cancelled=cancelled, detail=detail)
        if cancelled and stopped and not isinstance(error, KeyboardInterrupt):
            raise StageCancelled("Build cancelled before publication completed") from error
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
    target = PreparationTarget(
        recipe.directory,
        recipe.runtime_source,
        models,
        recipe.container_scripts
        if recipe.selection is not None and recipe.adapter != "comfyui"
        else SCRIPTS,
        image,
        recipe.runtime,
    )
    name = container_name(job.record.identifier, step.name)
    operation = f"{job.record.identifier}-{step.name}"
    verify: Callable[[], None] = partial(_model_check, recipe, models)
    container: str | None = name
    if recipe.adapter == "radiance" and step.name == "radiance-model":
        command = [
            sys.executable,
            str(SCRIPTS / "radiance_models.py"),
            "--recipe",
            str(recipe.directory),
            "--models",
            str(models),
            "--data-guard-fd",
            str(guards[1]),
            "--lock-sha256",
            _selected_model_lock_sha256(selection),
        ]
        if step.network:
            [filename] = step.files
            command.extend(("--approved-file", filename))
        container = None
    elif recipe.adapter == "comfyui" and step.name == "assets":
        [asset] = selection.assets
        lock_sha256, checkpoints = _approved_checkpoints(recipe, asset, selection)

        def verify_assets() -> None:
            for checkpoint in checkpoints:
                verify_checkpoint_for_use(checkpoint, checkpoint.path(models))

        verify = verify_assets
        command = comfyui_command(
            target,
            smoke=asset == "smoke",
            workflow=None if asset == "smoke" else asset.removeprefix("workflow:"),
            data_descriptor=guards[1],
            approved_files=step.files,
            lock_sha256=lock_sha256,
        )
        container = None
    elif recipe.adapter == "strata" and step.name == "models":
        create_managed_directory(artifact_path(models, ".cache"))
        create_managed_directory(artifact_path(models, recipe.data_subpath.as_posix()))
        if any(path.startswith("models/") for path in step.files):
            create_managed_directory(artifact_path(models, "models"))
        lock_sha256 = _selected_model_lock_sha256(selection)
        command = strata_command(
            target,
            uid=os.getuid(),
            gid=os.getgid(),
            operation_id=operation,
            noninteractive=True,
            use_draft=recipe.draft == "on",
            use_vision=recipe.vision != "off",
            approved_downloads=step.files,
            model_lock_sha256=lock_sha256,
        )
    elif recipe.adapter == "tabbyapi" and step.name in {"download", "convert"}:
        use_draft = any(item.name == "convert" for item in plan.stages)
        create_writable_paths(models, recipe.data_subpath, write_sources=step.network)
        command = exl3_command(
            target,
            "quantize-draft" if step.gpu else "download",
            uid=os.getuid(),
            gid=os.getgid(),
            groups=gpu_groups() if step.gpu else None,
            use_draft=use_draft,
            operation_id=operation,
            noninteractive=True,
            approved_files=None if step.gpu else step.files,
            model_lock_sha256=None if step.gpu else _selected_model_lock_sha256(selection),
        )
        if not step.gpu:
            verify = partial(_verify_downloads, recipe, models, source=use_draft)
    else:
        raise ValueError(f"Unsupported preparation stage {step.name} for {recipe.adapter}")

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


def _run_artifact_step(
    plan: RecipePreparationPlan,
    step: PreparationStep,
    image: str | None,
    job: PreparationJournal,
    guards: tuple[int, int],
    progress: Callable[[str], None] | None,
) -> None:
    recipe = plan.recipe
    try:
        if step.name == "assets":
            image = recipe.image
        elif image is None:
            raise ValueError("Preparation lacks a verified selected image identity")
        elif recipe.adapter == "radiance":
            observed = doctor.check_radiance_image(recipe)
            if observed.status != "PASS" or observed.detail != image:
                raise ValueError("The verified Radiance image changed; preview again")
        else:
            _require_image_id(recipe.image, image)
        _prepare_artifacts(plan, step, image, job, guards, progress)
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        stage = next(item for item in job.record.stages if item.name == step.name)
        if stage.state == "pending":
            # Command construction and preconditions can fail before any waiter is launched.
            job.finish_interrupted(
                execution_stopped=True,
                cancelled=cancellation_requested(job.directory),
                detail=str(error) or "Interrupted before artifact work started",
            )
        raise


def _reviewed_reuse(plan: RecipePreparationPlan, current: RecipePreparationPlan) -> str | None:
    build = plan.build
    if (
        build is None
        or plan.image_id is not None
        or not plan.stages
        or plan.stages[0].name != "build"
        or current.image_id is None
        or current.build is not None
    ):
        return None
    observed_build = plan_build(
        current.recipe.runtime_source, current.recipe.runtime_directory, image=current.recipe.image
    )
    if observed_build != build:
        return None
    # A ready preview omits the build-only inputs. Compare the same full closure,
    # retaining the freshly observed model and recipe inputs without resampling them.
    inputs = {item.path: item for item in current.selection.inputs}
    for item in observed_build.inputs:
        path = str(item.source)
        if not item.directory and path not in inputs:
            inputs[path] = snapshot_source_input(item.source)
    selection = replace(current.selection, inputs=tuple(inputs[path] for path in sorted(inputs)))
    observed = replace(
        current,
        image_id=None,
        build=observed_build,
        build_target=plan.build_target,
        stages=(plan.stages[0], *current.stages),
        selection=selection,
    )
    return current.image_id if observed == plan else None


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
        selected = refresh_selected_recipe(plan.recipe, prefix)
        if selected.selection != plan.recipe.selection:
            raise ValueError("Runtime selection changed; preview preparation again")
        selected = select_image(selected, plan.recipe.image_override)
        llm = selected.adapter != "comfyui"
        current = plan_recipe_preparation(
            selected,
            models,
            asset=next(iter(plan.selection.assets), None),
            context=plan.recipe.context if llm else None,
            draft=plan.recipe.draft if llm else None,
            vision=plan.recipe.vision if llm else None,
        )
        reuse_id = None
        if current != plan:
            reuse_id = _reviewed_reuse(plan, current)
            if reuse_id is None:
                raise ValueError("Preparation plan changed; preview it again")
        if not plan.stages:
            return None, inspect_recipe(plan.recipe, models).state
        names = tuple(stage.name for stage in plan.stages)
        target = plan.build_target
        pinned = None
        if plan.build is not None:
            if target is None:
                raise ValueError("Preparation lacks a reviewed Docker daemon")
            pinned = PinnedBuildRecord(
                plan.build.fingerprint, target.engine.endpoint, target.daemon
            )
        with create_job(prefix, plan.selection, names, pinned_build=pinned) as job:
            if started is not None:
                started(job.directory)
            image = plan.image_id
            guards = (installation, data)
            for step in plan.stages:
                if step.name == "build" and plan.build is not None and target is not None:
                    decision = (
                        PinnedImageDecision("missing", None, "Reviewed missing tag")
                        if reuse_id is None
                        else PinnedImageDecision(
                            "available", reuse_id, "Observed a competing image"
                        )
                    )
                    image = _build_image(
                        plan.build, target, decision, job, prefix, guards, progress
                    )
                else:
                    _run_artifact_step(plan, step, image, job, guards, progress)
            return job.record, inspect_recipe(plan.recipe, models).state
