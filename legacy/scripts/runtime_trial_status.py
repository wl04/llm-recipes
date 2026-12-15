"""Read the installed handoff for a successful standalone build without running a trial."""

import json
import stat
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from tarfile import TarError
from typing import Any, Literal

from candidate_model_inputs import (
    CandidateDownload,
    ComfyCheckpointDownload,
    Exl3Download,
    StrataMtpDownload,
)
from check_comfyui import load_checkpoint
from doctor import read_json
from exl3_artifacts import (
    check_conversion,
    check_locked_file,
    conversion_matches,
    conversion_path,
    locked_files,
    prepared_root,
    source_path,
)
from launcher import (
    Recipe,
    apply_runtime_pin,
    discover_recipes,
    instance_name,
    validate_selection,
)
from lifecycle_locks import conflicting_flock
from model_artifacts import (
    artifact_path,
    file_info,
    strata_mtp_cache,
    strata_mtp_inputs,
    strata_weight_sources,
    verify_inventory,
)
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
from strata_downloads import ChecksumKind, StrataDownload
from strata_downloads import verify as verify_strata_source
from strata_mtp_pin import (
    MTP_CONVERTERS,
    MTP_PACK_CONVERTERS,
    Q2_EXPERT_BYTES,
    donor_mtp_tensor_source,
    legacy_tools_match,
    mtp_artifact_matches,
    mtp_conversion_inputs,
    mtp_gguf_inventory,
    validate_draft_layout,
    validate_tensor_source,
)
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
    verification_action: Literal["attach", "resume"] | None = None
    verification_current: bool = False
    installation: TrialInstallation | None = None


@dataclass(frozen=True)
class TrialPrerequisite:
    """Local evidence only; the verifier still checks artifact integrity and compatibility."""

    action: Literal["local", "derive", "fetch", "fetch-blocked", "blocked"]
    summary: str
    detail: str
    path: Path | None = None
    size_bytes: int | None = None
    download: CandidateDownload | None = None

    @property
    def blocks_verification(self) -> bool:
        return self.action in ("fetch-blocked", "blocked")


def review_trial_build(
    application: Path, scope: BuildScope, identifier: str
) -> tuple[RuntimeBuildPlan, BuildJob, TrialInstallation]:
    """Validate the recorded build and installed launcher without contacting Docker."""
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
    plan, _, installed = review_trial_build(application, scope, identifier)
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
        plan, job, installed = review_trial_build(application, scope, identifier)
        if not (application / manifest_path(instance_name(recipe))).is_file():
            raise ValueError(f"Choose a canonical recipe for {plan.family}")
        recipes = discover_recipes(application / "recipes", name=recipe, local=False, bounded=True)
        selected = recipes[recipe]
        if selected.runtime_source.name != plan.family:
            raise ValueError(f"Choose a canonical recipe for {plan.family}")
        models = models.expanduser().resolve(strict=True)
        if not models.is_dir():
            raise ValueError("--models must name the selected data directory")
        attached = installed_trial_attachment(plan, job, selected, models, installed)
        report = _inspect_attachment(application, attached)
        image_review = None
        if attached.verification is not None and job.image_id is not None:
            image_review = TrialImageReview(job.image_id, attached.verification.commit)
        return replace(
            report, data_root=models, existing_image=image_review, installation=installed
        )
    except BuildInstallationError as error:
        return TrialHandoff(f"Trial handoff unavailable: {error}", installation_error=error)
    except _SCOPE_ERRORS as error:
        return TrialHandoff(f"Trial handoff unavailable: {error}")


def installed_trial_attachment(
    plan: RuntimeBuildPlan,
    job: BuildJob,
    recipe: Recipe,
    models: Path,
    installed: TrialInstallation,
) -> AttachedTrial:
    """Bind a recipe to the matching attachment identity for this installation."""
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
    plan = attached.plan
    busy = conflicting_flock(
        {
            plan.source.registry / f"{plan.family}-upgrade.lock": True,
            plan.prefix / "locks/trial-writers.lock": False,
            plan.prefix / ".install.lock": True,
        }
    )
    if busy is not None:
        return TrialHandoff(f"Runtime trial scope is busy ({busy.name}). Check again when idle.")
    return observe_trial_attachment(application, attached)


def observe_trial_attachment(
    application: Path,
    attached: AttachedTrial,
    *,
    approved_downloads: tuple[CandidateDownload, ...] = (),
    candidate_repairs: bool = False,
    verify_prepared_inputs: bool = False,
) -> TrialHandoff:
    """Observe the attachment without acquiring or probing execution guards."""
    plan, recipe, models = attached.plan, attached.recipe, attached.models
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
    try:
        versions = json.loads(plan.versions)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid candidate runtime version pins") from error
    issues = tuple(
        issue
        for issue in observe_trial_prerequisites(
            recipe,
            models,
            candidate_release=attached.key,
            candidate_versions=versions,
            approve_downloads=bool(approved_downloads),
            approved_downloads=approved_downloads,
            candidate_repairs=candidate_repairs,
            verify_prepared_inputs=verify_prepared_inputs,
        )
        if issue.blocks_verification
        or (issue.action == "fetch" and issue.download not in approved_downloads)
    )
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
            verification_action="attach",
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
            verification_action="resume" if evidence else None,
            verification_current=evidence is None,
        )
    if evidence is not None:
        return TrialHandoff(
            evidence,
            prerequisites,
            resume,
            prepare_command=prepare,
            blockers=blockers,
            verification_action="resume",
        )
    return TrialHandoff(
        "Verified for this recipe and data root; not adopted.",
        prerequisites,
        adopt_command=None if issues else tuple(attached.command("adopt")),
        prepare_command=prepare,
        blockers=blockers,
        verification_current=True,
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


def observe_trial_prerequisites(
    recipe: Recipe,
    models: Path,
    *,
    candidate_release: str | None = None,
    candidate_versions: dict[str, Any] | None = None,
    approve_downloads: bool = False,
    approved_downloads: tuple[CandidateDownload, ...] | None = None,
    candidate_repairs: bool = False,
    verify_prepared_inputs: bool = False,
) -> tuple[TrialPrerequisite, ...]:
    """Describe locked local inputs; hash prepared artifacts only for guarded preflight."""
    lock = validated_model_lock(recipe)
    if recipe.adapter == "strata":
        return _strata_prerequisites(
            recipe,
            models,
            lock,
            candidate_release,
            allow_downloads=approve_downloads,
            candidate_versions=candidate_versions,
            allow_mtp_repair=candidate_repairs
            and approve_downloads
            and (
                approved_downloads is None
                or any(isinstance(source, StrataMtpDownload) for source in approved_downloads)
            ),
            verify_prepared_inputs=verify_prepared_inputs,
        )
    try:
        if recipe.adapter == "comfyui":
            pin = load_checkpoint(recipe)
            path = pin.path(models)
            source = (
                ComfyCheckpointDownload(path, pin)
                if candidate_repairs and approve_downloads
                else None
            )
            try:
                verify_checkpoint(pin, path, checksum=False)
            except FileNotFoundError:
                return (_fetch_input(path, "ComfyUI checkpoint", pin.size_bytes, source),)
            return (
                replace(_local_input(path, "ComfyUI checkpoint", pin.size_bytes), download=source),
            )
        repair = candidate_repairs and approve_downloads
        observations = _exl3_sources(models, lock["target"], "target", repair=repair)
        if recipe.draft == "on":
            draft = _exl3_draft_conversion(
                recipe,
                models,
                lock,
                candidate_release,
                candidate_versions,
                verify=verify_prepared_inputs,
            )
            observations += (
                (draft,) if draft else _exl3_sources(models, lock["draft"], "draft", repair=repair)
            )
    except OSError, ValueError:
        return (
            TrialPrerequisite(
                "blocked",
                "Check locked model inputs",
                "Cannot validate the locked local model inputs.",
            ),
        )
    else:
        return observations


_EXL3_DRAFT_REUSE = "Reuse compatible EXL3 draft"


def trial_conversion_descriptions(
    family: str, draft: str, prerequisites: tuple[TrialPrerequisite, ...]
) -> tuple[str, ...]:
    """Describe recipe-local conversions separately from the saved input approval."""
    if family == "strata":
        work = ["Convert GGUF shards to a Strata pack if no compatible pack is available."]
        if draft == "on":
            work.append("Convert pinned tensors to MTP GGUF and an MTP draft if not reusable.")
        return tuple(work)
    if (
        family == "exllamav3-tabbyapi"
        and draft == "on"
        and not any(item.summary == _EXL3_DRAFT_REUSE for item in prerequisites)
    ):
        return ("Convert the locked draft source to an EXL3 draft.",)
    return ()


def _exl3_sources(
    models: Path, bundle: dict[str, Any], kind: str, *, repair: bool
) -> tuple[TrialPrerequisite, ...]:
    folder = source_path(models, bundle)
    observations = []
    label = f"locked EXL3 {kind} source"
    for name, spec in locked_files(bundle).items():
        path = artifact_path(folder, name)
        source = None
        if repair:
            checksum: ChecksumKind = "sha256" if "sha256" in spec else "git_blob_sha1"
            source = Exl3Download(
                path,
                bundle["repo_id"],
                bundle["revision"],
                name,
                spec["size_bytes"],
                checksum,
                spec[checksum],
            )
        try:
            check_locked_file(path, spec, verify=False)
        except FileNotFoundError:
            observations.append(_fetch_input(path, label, spec["size_bytes"], source))
        else:
            observations.append(
                replace(_local_input(path, label, spec["size_bytes"]), download=source)
            )
    return tuple(observations)


def _exl3_draft_conversion(
    recipe: Recipe,
    models: Path,
    lock: dict[str, Any],
    candidate_release: str | None,
    candidate_versions: dict[str, Any] | None,
    *,
    verify: bool = False,
) -> TrialPrerequisite | None:
    root = models / recipe.data_subpath
    donor = Path(recipe.runtime).name if "/" in recipe.runtime else "base"
    for release, expected_versions in ((candidate_release, candidate_versions), (donor, None)):
        versions = expected_versions
        if release is None:
            continue
        prepared = prepared_root(root, release)
        path = conversion_path(prepared, lock)
        receipt = artifact_path(path, "prepared.json")
        if not _path_exists(path):
            continue
        if release == donor:
            if not _path_exists(receipt):
                continue
            record = read_json(receipt, bounded=True)
            if not conversion_matches(record, lock):
                continue
            versions = record.get("build")
        if not isinstance(versions, dict):
            raise ValueError(f"Missing EXL3 draft build evidence: {receipt}")
        check_conversion(prepared, lock, versions, verify=verify)
        return TrialPrerequisite(
            "local", _EXL3_DRAFT_REUSE, f"Verify converted EXL3 draft: {path}", path
        )
    return None


def _strata_prerequisites(
    recipe: Recipe,
    models: Path,
    lock: dict[str, Any],
    candidate_release: str | None,
    *,
    allow_downloads: bool,
    candidate_versions: dict[str, Any] | None,
    allow_mtp_repair: bool,
    verify_prepared_inputs: bool = False,
) -> tuple[TrialPrerequisite, ...]:
    root = models / recipe.data_subpath
    projector = lock.get("projector")
    vision = recipe.vision == "cpu"
    observations = []
    projector_output = None
    if vision and projector:
        path = artifact_path(root / "prepared", projector["path"])
        if _path_exists(path):
            observations.append(
                _locked_file_observation(
                    path, projector, "CPU projector", verify=verify_prepared_inputs
                )
            )
        else:
            projector_output = path
    for path, spec in strata_weight_sources(root, lock, projector, use_vision=vision):
        is_projector = projector is not None and spec["path"] == projector["source"]
        observation = _locked_file_observation(
            path, spec, "CPU projector source" if is_projector else "GGUF shard"
        )
        if allow_downloads and observation.action in ("fetch-blocked", "local"):
            try:
                source = StrataDownload(
                    path,
                    spec.get("repository", lock["repository"]),
                    spec.get("revision", lock["revision"]),
                    spec["path"],
                    spec["size_bytes"],
                    spec["sha256"],
                )
            except ValueError:
                observation = replace(
                    observation, action="blocked", detail="Invalid locked Strata download identity."
                )
            else:
                if observation.action == "fetch-blocked":
                    observation = replace(
                        observation,
                        action="fetch",
                        download=source,
                        summary=f"Fetch {source.filename}",
                        detail=f"Fetch {source.repository}@{source.revision}/{source.filename}",
                    )
                else:
                    observation = replace(observation, download=source)
        observations.append(observation)
        if (
            projector is not None
            and is_projector
            and projector_output
            and observation.action in ("local", "fetch")
        ):
            observations.append(
                TrialPrerequisite(
                    "derive",
                    "Derive CPU projector",
                    f"Derive CPU projector from {path}",
                    projector_output,
                    projector["size_bytes"],
                )
            )
    if recipe.draft == "on":
        observations.append(
            _strata_mtp_prerequisite(
                recipe,
                models,
                root,
                lock,
                candidate_release,
                candidate_versions,
                allow_repair=allow_mtp_repair,
            )
        )
    return tuple(observations)


@dataclass(frozen=True)
class StrataMtpPins:
    tensors: dict[str, str]
    tools: dict[str, Any]


def _strata_mtp_prerequisite(
    recipe: Recipe,
    models: Path,
    root: Path,
    lock: dict[str, Any],
    candidate_release: str | None,
    candidate_versions: dict[str, Any] | None,
    *,
    allow_repair: bool,
    pins: StrataMtpPins | None = None,
    approved_donor: Path | None = None,
) -> TrialPrerequisite:
    mtp = lock["mtp"]
    source = None
    try:
        repo, revision = mtp["repository"], mtp["revision"]
        url = _mtp_url(repo, revision)
        cache = strata_mtp_cache(models, repo, revision)
        if candidate_versions is not None:
            source = StrataMtpDownload(
                cache, repo, revision, candidate_versions["sources"]["strata"]["sha256"]
            )
        donor = Path(recipe.runtime).name if "/" in recipe.runtime else "base"
        stale = None
        conditional_donor = None
        for release in dict.fromkeys((candidate_release, donor)):
            if not release:
                continue
            prepared = artifact_path(root, f"prepared/{release}")
            if not _path_exists(prepared):
                continue
            result = _mtp_preparation(
                prepared, cache, lock, candidate_versions, pins, final=release == candidate_release
            )
            if result in ("conditional", "needs-tensors") and allow_repair and pins is None:
                conditional_donor = prepared
            elif result in ("local", "conditional"):
                detail = f"{prepared}: check MTP compatibility against the verified image."
                return TrialPrerequisite(
                    "local", "Check prepared MTP inputs", detail, prepared, download=source
                )
            elif result in ("incompatible", "needs-tensors"):
                stale = prepared
        hashes = pins.tensors if pins is not None else None
        if _path_exists(cache):
            validate_tensor_source(cache, url, hashes)
            return TrialPrerequisite(
                "local", "Reuse pinned MTP tensors", str(cache), cache, download=source
            )
        if stale is not None and (not allow_repair or stale != approved_donor):
            raise ValueError(f"Incompatible MTP preparation: {stale}; supply pinned local tensors.")
    except (KeyError, OSError, TypeError, ValueError) as error:
        return TrialPrerequisite("blocked", "Conflicting MTP inputs", str(error))
    if source is None or not allow_repair:
        return TrialPrerequisite(
            "fetch-blocked",
            "Missing local MTP cache",
            f"Missing local MTP cache: {cache}; no compatible preparation found.",
            cache,
        )
    item = _fetch_input(cache, "MTP cache", None, source)
    donor_detail = (
        f"; check the recorded donor at {conditional_donor} first" if conditional_donor else ""
    )
    return replace(
        item,
        summary="Fetch MTP cache if needed",
        detail=(
            f"{item.detail} only if the verified image confirms the tensor pins and no local MTP "
            f"input is available{donor_detail}. Conflicting inputs block the batch."
        ),
        path=conditional_donor or cache,
    )


_MTP_FILES = {"experts.bin", "dense.bin", "dense.txt", "draft_vocab.bin"}


def _mtp_url(repository: str, revision: str) -> str:
    return f"https://huggingface.co/{repository}/resolve/{revision}/"


def _mtp_artifact_records(prepared: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    path = artifact_path(prepared, "artifacts.json")
    if not _path_exists(path):
        if "artifact_schema" in receipt:
            raise ValueError(f"Missing artifact receipt: {path}")
        return {}
    artifacts = read_json(path, bounded=True)
    if artifacts.get("schema") != 1:
        raise ValueError(f"Invalid MTP artifact receipt: {path}")
    for kind in ("mtp", "mtp_gguf"):
        if kind in artifacts and not isinstance(artifacts[kind], dict):
            raise ValueError(f"Invalid MTP artifact receipt: {path}")
    return artifacts


def _check_draft_files(
    draft: Path, inputs: dict[str, Any], record: dict[str, Any] | None, *, verify: bool
) -> None:
    for name in _MTP_FILES:
        file_info(artifact_path(draft, name))
    validate_draft_layout(draft, inputs["expert_quantization"], q2_expert_bytes=Q2_EXPERT_BYTES)
    if record is not None:
        files = record["files"]
        if not isinstance(files, dict) or not files.keys() >= _MTP_FILES:
            raise ValueError(f"Incomplete MTP artifact receipt: {draft}")
        verify_inventory(draft, files, verify=verify, sizes_only=not verify)


def _mtp_preparation(
    prepared: Path,
    cache: Path,
    lock: dict[str, Any],
    versions: dict[str, Any] | None,
    pins: StrataMtpPins | None,
    *,
    final: bool,
) -> Literal["absent", "incompatible", "needs-tensors", "conditional", "local"]:
    draft = artifact_path(prepared, "mtp/rt")
    draft_exists = _path_exists(draft)
    receipt_path = artifact_path(prepared, "prepared.json")
    if not final and not draft_exists and not _path_exists(receipt_path):
        if _path_exists(artifact_path(prepared, "mtp")) or _path_exists(
            artifact_path(prepared, "artifacts.json")
        ):
            raise ValueError(f"Unreceipted MTP preparation: {prepared}")
        return "absent"
    receipt = read_json(receipt_path, bounded=True)
    models, image = receipt["models"], receipt["image"]
    if final and (
        models != {name: value for name, value in lock.items() if name != "projector"}
        or image != versions
    ):
        raise ValueError(f"Conflicting candidate preparation: {prepared}")
    records = _mtp_artifact_records(prepared, receipt)
    record, gguf = records.get("mtp"), records.get("mtp_gguf")
    if record is not None and not draft_exists:
        raise ValueError(f"Missing recorded MTP draft: {draft}")
    inputs = strata_mtp_inputs(lock)
    have_mtp = isinstance(models, dict) and "mtp" in models
    if versions is not None and have_mtp:
        gguf_files = (
            mtp_gguf_inventory(
                gguf, mtp_conversion_inputs(gguf, MTP_PACK_CONVERTERS)["expert_quantization"]
            )
            if gguf is not None and not final
            else None
        )
        legacy_draft = record is None and draft_exists and strata_mtp_inputs(models) == inputs
        if record is not None:
            compatible = pins is None or mtp_artifact_matches(
                record, {**inputs, "tensors": pins.tensors}, pins.tools
            )
            draft_inputs = (
                inputs if final and pins is None else mtp_conversion_inputs(record, MTP_CONVERTERS)
            )
            _check_draft_files(draft, draft_inputs, record, verify=pins is not None)
        else:
            compatible = legacy_draft and (final or legacy_tools_match(image, versions))
            if compatible:
                _check_draft_files(draft, inputs, None, verify=False)
        if compatible:
            return "conditional" if record is not None and not final and pins is None else "local"
        if gguf is not None and gguf_files is not None:
            verify_inventory(
                draft.parent, gguf_files, verify=pins is not None, sizes_only=pins is None
            )
            if pins is None:
                return "conditional"
            if mtp_artifact_matches(
                gguf,
                {**inputs, "tensors": pins.tensors},
                {name: pins.tools[name] for name in ("llama_cpp", *MTP_PACK_CONVERTERS)},
            ):
                return "local"
        if not final and not _path_exists(cache):
            source = donor_mtp_tensor_source(
                prepared,
                models,
                inputs["repository"],
                inputs["revision"],
                pins.tensors if pins is not None else None,
            )
            if source is not None:
                return "local"
            if legacy_draft and gguf is None:
                # An intact ordinary preparation can require a different candidate converter.
                _check_draft_files(draft, inputs, None, verify=False)
                return "needs-tensors"
    if final:
        raise ValueError(f"Incompatible candidate MTP preparation: {prepared}")
    if draft_exists or gguf is not None or _path_exists(draft.parent):
        return "incompatible"
    return "absent"


def verify_candidate_mtp(
    recipe: Recipe,
    models: Path,
    candidate_release: str,
    versions: dict[str, Any],
    item: TrialPrerequisite,
    pins: StrataMtpPins,
) -> bool:
    """Return whether the reviewed exact fetch is still needed."""
    current = _strata_mtp_prerequisite(
        recipe,
        models,
        models / recipe.data_subpath,
        validated_model_lock(recipe),
        candidate_release,
        versions,
        allow_repair=item.action == "fetch",
        approved_donor=item.path,
        pins=pins,
    )
    if current.blocks_verification:
        raise ValueError(current.detail)
    if current.download != item.download:
        raise ValueError("MTP input changed; review candidate tests again")
    return current.action == "fetch"


def _fetch_input(
    path: Path,
    label: str,
    size: int | None,
    source: CandidateDownload | None,
) -> TrialPrerequisite:
    if source is None:
        return TrialPrerequisite(
            "fetch-blocked", f"Missing {label}", f"Missing {label}: {path}", path, size
        )
    pin = source.checkpoint if isinstance(source, ComfyCheckpointDownload) else source
    remote = f"{pin.repository}@{pin.revision}"
    if not isinstance(pin, StrataMtpDownload):
        remote += f"/{pin.filename}"
    return TrialPrerequisite("fetch", f"Fetch {label}", f"Fetch {remote}", path, size, source)


def _local_input(path: Path, label: str, size_bytes: int) -> TrialPrerequisite:
    return TrialPrerequisite(
        "local", f"Local {label}", f"Check locked contents: {path}", path, size_bytes
    )


def _locked_file_observation(
    path: Path, spec: dict[str, Any], label: str, *, verify: bool = False
) -> TrialPrerequisite:
    size_bytes = spec["size_bytes"]
    try:
        if file_info(path).st_size != size_bytes:
            summary = f"Size differs from the lock for {label}"
            return TrialPrerequisite("blocked", summary, f"{summary}: {path}", path, size_bytes)
        if verify:
            verify_strata_source(path, size_bytes, spec["sha256"])
    except FileNotFoundError:
        summary = f"Missing {label}"
        return TrialPrerequisite("fetch-blocked", summary, f"{summary}: {path}", path, size_bytes)
    except OSError, ValueError:
        summary = f"Cannot check {label}"
        return TrialPrerequisite("blocked", summary, f"{summary}: {path}", path, size_bytes)
    return _local_input(path, label, size_bytes)
