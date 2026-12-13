"""Read the installed handoff for a successful standalone build without running a trial."""

import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from tarfile import TarError
from typing import Any

from check_comfyui import load_checkpoint
from doctor import read_json
from exl3_artifacts import check_locked_file, locked_files, source_path
from launcher import (
    Recipe,
    apply_runtime_pin,
    discover_recipes,
    instance_name,
    validate_selection,
)
from lifecycle_locks import conflicting_flock
from model_artifacts import artifact_path, file_info, strata_mtp_cache, strata_weight_sources
from preparation_recovery import require_no_interrupted_jobs
from prepare_comfyui_models import CheckpointVerificationUnconfirmed, verify_checkpoint
from runtime_build_jobs import BuildJob, BuildScope, read_successful_runtime_build
from runtime_build_plan import (
    BuildInstallationError,
    RuntimeBuildPlan,
    TrialInstallation,
    review_trial_installation,
    validate_runtime_build,
)
from runtime_selection import Adoption, read_selection, runtime_inputs
from runtime_trial_cli import AttachedTrial, canonical_trial_config
from upgrade_runtime import check_model_smoke_evidence, validated_model_lock
from upgrade_strata import check_trial_worktree, manifest_path

_SCOPE_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    KeyError,
    TypeError,
    TarError,
    subprocess.SubprocessError,
)
_RECHECK = (
    "Local observation only. The CLI checks live Docker access, the immutable image, "
    "GPU suitability, and preparation or adoption requirements."
)


@dataclass(frozen=True)
class TrialImageReview:
    image_id: str
    launcher_commit: str


@dataclass(frozen=True)
class TrialHandoff:
    status: str
    prerequisites: tuple[str, ...] = ()
    verify_command: tuple[str, ...] | None = None
    adopt_command: tuple[str, ...] | None = None
    prepare_command: tuple[str, ...] | None = None
    installation_error: BuildInstallationError | None = None
    blockers: tuple[str, ...] = ()
    data_root: Path | None = None
    existing_image: TrialImageReview | None = None


@dataclass(frozen=True)
class _Prerequisite:
    summary: str
    detail: str


def _successful_build(
    application: Path, scope: BuildScope, identifier: str
) -> tuple[RuntimeBuildPlan, BuildJob, TrialInstallation]:
    if application != scope.prefix / "app":
        raise ValueError("Open the launcher installed at the build's prefix")
    plan, job = read_successful_runtime_build(scope, identifier)
    installed = review_trial_installation(plan)
    if installed.matches_build(plan):
        validate_runtime_build(replace(plan, installation_stamp=installed.stamp))
    else:
        validate_runtime_build(plan, verification=installed)
    return plan, job, installed


def trial_recipes(application: Path, scope: BuildScope, identifier: str) -> tuple[str, ...]:
    """List canonical recipes of the built family after checking the persisted build and install."""
    plan, _, installed = _successful_build(application, scope, identifier)
    verification = None if installed.matches_build(plan) else installed
    compatible = []
    for recipe in discover_recipes(application / "recipes", local=False, bounded=True).values():
        if recipe.runtime_source.name == plan.family:
            canonical_trial_config(plan, recipe, verification=verification)
            compatible.append(recipe.name)
    return tuple(compatible)


def inspect_trial_handoff(
    application: Path, scope: BuildScope, identifier: str, recipe: str, models: Path
) -> TrialHandoff:
    """Report scoped evidence and commands for explicit execution in the installed CLI."""
    try:
        plan, job, installed = _successful_build(application, scope, identifier)
        if not (application / manifest_path(instance_name(recipe))).is_file():
            raise ValueError(f"Choose a canonical recipe for {plan.family}")
        recipes = discover_recipes(application / "recipes", name=recipe, local=False, bounded=True)
        selected = recipes[recipe]
        if selected.runtime_source.name != plan.family:
            raise ValueError(f"Choose a canonical recipe for {plan.family}")
        models = models.expanduser().resolve(strict=True)
        if not models.is_dir():
            raise ValueError("--models must name the selected data directory")
        attached = _installed_attachment(plan, job, selected, models, installed)
        report = _inspect_attachment(application, attached)
        image_review = None
        if attached.verification is not None and job.image_id is not None:
            image_review = TrialImageReview(job.image_id, attached.verification.commit)
        return replace(report, data_root=models, existing_image=image_review)
    except BuildInstallationError as error:
        return TrialHandoff(f"Trial handoff unavailable: {error}", installation_error=error)
    except _SCOPE_ERRORS as error:
        return TrialHandoff(f"Trial handoff unavailable: {error}")


def _installed_attachment(
    plan: RuntimeBuildPlan,
    job: BuildJob,
    recipe: Recipe,
    models: Path,
    installed: TrialInstallation,
) -> AttachedTrial:
    if installed.matches_build(plan):
        config = canonical_trial_config(plan, recipe)
        legacy = AttachedTrial(
            replace(plan, installation_stamp=installed.stamp), job, recipe, models, config
        )
        if plan.installation_stamp is not None or not _prior_first_install(legacy):
            return legacy
    config = canonical_trial_config(plan, recipe, verification=installed)
    return AttachedTrial(plan, job, recipe, models, config, installed)


def _prior_first_install(legacy: AttachedTrial) -> bool:
    if not _path_exists(legacy.record):
        return False
    recorded = read_json(legacy.record, bounded=True).get("build_attachment")
    if not isinstance(recorded, dict) or not isinstance(stamp := recorded.get("installation"), str):
        return False
    current = legacy.scope()
    return stamp != current["installation"] and recorded == {**current, "installation": stamp}


def _path_exists(path: Path) -> bool:
    if path.resolve() != path:
        raise ValueError(f"Redirected trial path: {path}")
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _selection(application: Path, attached: AttachedTrial) -> tuple[Adoption | None, bool]:
    recipe = attached.recipe
    stack = read_selection(attached.plan.prefix, recipe.name)
    if stack is None:
        return None, False
    validate_selection(recipe, application, stack)
    if stack.models != str(attached.models):
        raise ValueError(
            f"{recipe.name}: local selection belongs to another data root: {stack.models}"
        )
    apply_runtime_pin(recipe, application, stack.active)
    for entry in stack.entries:
        if entry.trial == str(attached.candidate):
            expected = attached.pins.relative_to("runtimes").as_posix()
            if entry.pin.runtime != expected or entry.pin.image != attached.job.image_id:
                raise ValueError(f"{recipe.name}: local selection differs from the scoped trial")
            return entry, entry != stack.entries[-1]
    return None, False


def _inspect_attachment(application: Path, attached: AttachedTrial) -> TrialHandoff:
    plan, recipe, models = attached.plan, attached.recipe, attached.models
    busy = conflicting_flock(
        {
            plan.source.registry / f"{plan.family}-upgrade.lock": True,
            plan.prefix / "locks/trial-writers.lock": False,
            plan.prefix / ".install.lock": True,
        }
    )
    if busy is not None:
        return TrialHandoff(f"Runtime trial scope is busy ({busy.name}). Check again when idle.")
    files = attached.files()
    state: dict[str, Any] | None = None
    complete = False
    if _path_exists(attached.record):
        if not stat.S_ISREG(attached.record.lstat().st_mode):
            raise ValueError(f"Invalid trial record: {attached.record}")
        state = read_json(attached.record, bounded=True)
        attached.check_state(state, files)
        if not _path_exists(attached.candidate) or not attached.candidate.is_dir():
            raise ValueError(f"Attached trial checkout is missing: {attached.candidate}")
        check_trial_worktree(
            plan.source.checkout, attached.candidate, f"{plan.family}-{attached.key}"
        )
        complete = attached.check_worktree(files, complete=False)
    elif _path_exists(attached.candidate):
        raise ValueError(
            f"Candidate checkout exists without an attached trial record: {attached.candidate}"
        )

    require_no_interrupted_jobs(plan.prefix, models)
    adoption, superseded = _selection(application, attached)
    issues = _local_prerequisites(attached, validated_model_lock(recipe))
    prerequisites = (*(issue.detail for issue in issues), _RECHECK)
    blockers = tuple(dict.fromkeys(issue.summary for issue in issues))
    prepare = None
    if issues:
        prerequisites += (
            "The preparation preview targets the installed recipe, not the candidate runtime.",
        )
        prepare = (
            str(plan.prefix / "bin/llm-recipes"),
            "prepare",
            recipe.name,
            "--models",
            str(models),
            *(("--smoke",) if recipe.adapter == "comfyui" else ()),
            "--dry-run",
        )
    if superseded:
        return TrialHandoff("Superseded: a newer trial is selected for this recipe.", prerequisites)
    if state is None:
        if adoption is not None:
            raise ValueError("Local selection refers to a missing attached trial record")
        return TrialHandoff(
            "Launcher installation changed. Fresh verification is required."
            if attached.verification is not None
            else "Image built; not attached or verified with this recipe.",
            prerequisites,
            tuple(attached.command("attach")),
            prepare_command=prepare,
            blockers=blockers,
        )
    resume = tuple(attached.command("resume"))
    evidence = _smoke_status(attached, state, complete, adoption)
    if adoption is not None:
        status = (
            "Adopted locally; recorded smoke evidence is current."
            if evidence is None
            else f"Adopted locally; {evidence}"
        )
        return TrialHandoff(
            status,
            prerequisites,
            resume if evidence else None,
            prepare_command=prepare,
            blockers=blockers,
        )
    if evidence is not None:
        return TrialHandoff(
            evidence, prerequisites, resume, prepare_command=prepare, blockers=blockers
        )
    return TrialHandoff(
        "Verified for this recipe and data root; not adopted.",
        prerequisites,
        adopt_command=None if issues else tuple(attached.command("adopt")),
        prepare_command=prepare,
        blockers=blockers,
    )


def _smoke_status(
    attached: AttachedTrial, state: dict[str, Any], complete: bool, adoption: Adoption | None
) -> str | None:
    if not complete:
        return "Attached; candidate staging is incomplete."
    if "model_smoke" not in state:
        return "Attached; not verified for this recipe."
    image_id = attached.job.image_id
    assert image_id is not None
    try:
        if state.get("image_id") != image_id:
            raise ValueError("The successful build image was not recorded on the trial")
        check_model_smoke_evidence(
            attached.key, state, image_id, observation_prefix=attached.plan.prefix
        )
        if adoption is not None:
            recipe = attached.recipe
            runtime = attached.candidate / attached.pins
            source = runtime.parents[1]
            verified_smoke = state["model_smoke"]["recipes"][recipe.name]
            if adoption.smoke != verified_smoke or adoption.pin.inputs != runtime_inputs(
                runtime, source
            ):
                raise ValueError("The installed selection and trial evidence differ")
    except CheckpointVerificationUnconfirmed as error:
        return f"Verification evidence is unconfirmed: {error}"
    except _SCOPE_ERRORS as error:
        return f"Verification evidence is stale: {error}"
    return None


def _local_prerequisites(
    attached: AttachedTrial, lock: dict[str, Any]
) -> tuple[_Prerequisite, ...]:
    recipe, models = attached.recipe, attached.models
    if recipe.adapter == "strata":
        root = models / recipe.data_subpath
        projector = lock.get("projector")
        vision = recipe.vision == "cpu"
        issues = []
        if vision and projector:
            path = artifact_path(root / "prepared", projector["path"])
            if _path_exists(path) and (
                issue := _locked_file_issue(path, projector, "CPU projector")
            ):
                issues.append(issue)
        for path, spec in strata_weight_sources(root, lock, projector, use_vision=vision):
            is_projector = projector and spec["path"] == projector["source"]
            label = "CPU projector source" if is_projector else "GGUF shard"
            if issue := _locked_file_issue(path, spec, label):
                issues.append(issue)
        if recipe.draft == "on" and not any(
            (root / "prepared" / release / "prepared.json").is_file()
            for release in (attached.key, attached.donor_release)
        ):
            mtp = lock["mtp"]
            cache = strata_mtp_cache(models, mtp["repository"], mtp["revision"])
            if not cache.exists():
                issues.append(
                    _Prerequisite(
                        "Missing local MTP cache",
                        f"Missing local MTP cache: {cache}; "
                        "no candidate or donor preparation found.",
                    )
                )
        return tuple(issues)
    try:
        if recipe.adapter == "comfyui":
            pin = load_checkpoint(recipe)
            verify_checkpoint(pin, pin.path(models), checksum=False)
        else:
            target = lock["target"]
            folder = source_path(models, target)
            missing = []
            for name, spec in locked_files(target).items():
                path = artifact_path(folder, name)
                try:
                    check_locked_file(path, spec, verify=False)
                except FileNotFoundError:
                    missing.append(
                        _Prerequisite(
                            "Missing locked EXL3 source", f"Missing locked EXL3 source: {path}"
                        )
                    )
            return tuple(missing)
    except (OSError, ValueError) as error:
        return (_Prerequisite("Check locked model inputs", str(error)),)
    return ()


def _locked_file_issue(path: Path, spec: dict[str, Any], label: str) -> _Prerequisite | None:
    try:
        if file_info(path).st_size != spec["size_bytes"]:
            summary = f"Size differs from the lock for {label}"
            return _Prerequisite(summary, f"{summary}: {path}")
    except FileNotFoundError:
        summary = f"Missing {label}"
        return _Prerequisite(summary, f"{summary}: {path}")
    except (OSError, ValueError) as error:
        summary = f"Cannot check {label}"
        return _Prerequisite(summary, f"{summary}: {error}")
    return None
