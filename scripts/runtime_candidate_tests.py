"""Repair approved candidate inputs and verify explicit recipe targets locally."""

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from tarfile import TarError
from typing import Any, Literal
from uuid import uuid4

from candidate_admission import require_candidate_admission, require_candidate_test_admission
from candidate_model_inputs import (
    CandidateDownload,
    ComfyCheckpointDownload,
    Exl3Download,
    StrataMtpDownload,
)
from exl3_artifacts import inspect_source, source_path
from launcher import comfyui_data_guard, discover_recipes, instance_name, refresh_sudo_ticket
from lifecycle_locks import (
    conflicting_flock,
    data_guard,
    data_root_identity,
    file_guard,
    require_data_root,
    trial_guard,
)
from preparation_recovery import require_no_interrupted_jobs
from prepare_comfyui_models import Checkpoint, load_smoke_checkpoint, prepare_checkpoint
from private_records import (
    MAX_METADATA_BYTES,
    read_bounded_record,
    read_private_record,
    replace_private_record,
)
from runtime_build_jobs import (
    JOB_DIRECTORY,
    BuildJob,
    BuildScope,
    inspect_runtime_build_result,
    read_runtime_build,
    read_successful_runtime_build,
)
from runtime_build_plan import (
    RuntimeBuildPlan,
    TrialInstallation,
    review_trial_installation,
    validate_runtime_build,
)
from runtime_trial_cli import AttachedTrial, canonical_trial_config
from runtime_trial_status import (
    StrataMtpPins,
    TrialHandoff,
    TrialPrerequisite,
    installed_trial_attachment,
    observe_trial_attachment,
    observe_trial_prerequisites,
    review_trial_build,
    verify_candidate_mtp,
)
from strata_downloads import StrataDownload, fetch_locked_file, fetch_strata_source
from strata_downloads import verify as verify_strata_source
from strata_mtp_pin import FETCH_TOOL, MTP_CONVERTERS, TOOLS_DIRECTORY, reviewed_tensor_hashes
from trial_process import (
    StoppedTrialFailure,
    TrialPreflightRefusal,
    retain_trial_guards,
    run_trial_process,
    trial_sudo_interactive,
    trial_sudo_mode,
)
from upgrade_strata import docker_query

CANDIDATE_TEST_JOURNAL = "candidate-tests.json"
CANDIDATE_TEST_EXECUTION_RECORD = ".candidate-test-execution.json"


class _VerificationDetail(StrEnum):
    EXISTING = "Existing verification matched"
    FAILED_STOPPED = "Verification failed; isolate cleanup confirmed. See trial logs."
    CLEANUP_UNCONFIRMED = "Verification did not complete; cannot confirm isolate cleanup."
    LEGACY_FAILURE = "Verification failed. See trial logs."


class _Stop(StrEnum):
    APPROVAL = "Candidate approval could not be used; reopen the saved approval."
    BLOCKED_INPUT = "Local prerequisites block verification; review the selected inputs."
    BLOCKED_DOWNLOAD = "A required download is blocked; review the selected inputs."
    SCOPE = "Could not revalidate the build attempt, data directory or inputs; review them again."
    ATTACHMENT = "A candidate attachment could not be verified with the reviewed scope."
    DOWNLOAD = (
        "An approved download could not be completed; check the locked source and destination."
    )
    AUTHENTICATION = "Authenticate before starting candidate tests."
    INTERRUPTED = "Candidate tests interrupted."
    PREFLIGHT = "Smoke preflight refused launch; check running workloads and resume the tests."
    RECONCILE = "Reconcile the trial before retrying; its exact outcome or cleanup is unconfirmed."
    ROOT_BUSY = "Another candidate test requires reconciliation in this data directory."
    RESULT = "The candidate verification result could not be published."


class _CandidateStop(ValueError):
    def __init__(self, reason: _Stop) -> None:
        super().__init__(reason)
        self.reason = reason


_SCOPE_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    KeyError,
    TypeError,
    TarError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class CandidateTestAttempt:
    identifier: str
    attempt: str
    image_id: str


@dataclass(frozen=True)
class CandidateRecipeTest:
    recipe_id: str
    draft: str
    vision: str
    config_sha256: tuple[tuple[str, str], ...]
    prerequisites: tuple[TrialPrerequisite, ...]


@dataclass(frozen=True)
class CandidateTestReview:
    scope: BuildScope
    family: str
    release: str
    plan_sha256: str
    installation: TrialInstallation
    data_root: Path
    data_root_identity: tuple[int, int]
    recipes: tuple[CandidateRecipeTest, ...]
    attempt: CandidateTestAttempt | None
    retry_of: str | None = None
    repair_schema: int = 2
    replace_sha256: str | None = None

    @property
    def downloads(self) -> tuple[CandidateDownload, ...]:
        by_source: dict[tuple[type, object], CandidateDownload] = {}
        by_path: dict[Path, CandidateDownload] = {}
        inventories: dict[Path, set[Exl3Download]] = {}
        downloads: dict[Path, CandidateDownload] = {}
        for target in self.recipes:
            bundles: dict[Path, set[Exl3Download]] = {}
            for item in target.prerequisites:
                source = item.download
                if source is None and item.action != "fetch":
                    continue
                if (
                    source is None
                    or item.path is None
                    or (source.path != item.path and not isinstance(source, StrataMtpDownload))
                ):
                    raise ValueError("Missing locked identity for a candidate source")
                if not item.path.is_relative_to(self.data_root) or not source.path.is_relative_to(
                    self.data_root
                ):
                    raise ValueError("Candidate input is outside the reviewed data directory")
                if (
                    by_source.setdefault((type(source), source.identity), source) != source
                    or by_path.setdefault(source.path, source) != source
                ):
                    raise ValueError(f"Conflicting candidate download scope: {source.path}")
                if isinstance(source, Exl3Download):
                    bundles.setdefault(source.path.parent, set()).add(source)
                if item.action == "fetch":
                    downloads.setdefault(source.path, source)
            for path, files in bundles.items():
                if inventories.setdefault(path, files) != files:
                    raise ValueError(f"Conflicting EXL3 bundle inventory: {path}")
        return tuple(downloads.values())


@dataclass(frozen=True)
class CandidateTestOutcome:
    recipe_id: str
    status: Literal["passed", "failed", "unrun", "running"]
    detail: str | None = None


@dataclass(frozen=True)
class CandidateTestResult:
    attempt: CandidateTestAttempt | None
    outcomes: tuple[CandidateTestOutcome, ...]
    stopped: str | None = None


@dataclass(frozen=True)
class CandidateTestBatch:
    identifier: str
    generation: str
    review: CandidateTestReview
    attempt: CandidateTestAttempt | None
    outcomes: tuple[CandidateTestOutcome, ...]
    pending: tuple[str, ...]
    stopped: str | None = None
    reconcile_required: bool = False
    schema: int = 2
    progress: tuple[str, ...] = ()

    def with_stage(self, stage: str) -> CandidateTestBatch:
        """Keep a bounded tail of stage transitions, never raw process output."""
        return replace(self, progress=(*self.progress[-15:], stage[:180]))


def review_candidate_tests(
    application: Path,
    scope: BuildScope,
    identifier: str,
    recipe_ids: tuple[str, ...],
    data_root: Path,
    *,
    replace_batch: CandidateTestBatch | None = None,
) -> CandidateTestReview:
    """Review explicit recipe IDs against a recorded success, without contacting Docker."""
    plan, job, installed = review_trial_build(application, scope, identifier)
    review = _review(plan, installed, recipe_ids, data_root, job)
    if replace_batch is None:
        return review
    if read_candidate_tests(scope, identifier) != replace_batch:
        raise ValueError("Candidate test batch is stale; reopen the saved approval")
    previous = replace_batch.review
    if (
        previous.data_root != review.data_root
        or previous.data_root_identity != review.data_root_identity
        or (replace_batch.attempt is not None and replace_batch.attempt != review.attempt)
    ):
        raise ValueError("Candidate test scope changed; leave the approved results intact")
    if candidate_recovery_pending(replace_batch):
        raise _CandidateStop(_Stop.RECONCILE)
    if previous.installation != review.installation and any(
        item.status != "unrun" for item in replace_batch.outcomes
    ):
        raise ValueError("Candidate test scope changed; leave the approved results intact")
    digest = hashlib.sha256(_batch_payload(replace_batch)).hexdigest()
    return replace(review, replace_sha256=digest)


def review_candidate_test_plan(
    plan: RuntimeBuildPlan, recipe_ids: tuple[str, ...], data_root: Path
) -> CandidateTestReview:
    """Review tests alongside a build plan, without approving, building, or fetching."""
    validate_runtime_build(plan)
    installed = review_trial_installation(plan)
    if plan.installation_stamp != installed.stamp:
        raise ValueError("Review the build and tests at the same launcher installation")
    return _review(plan, installed, recipe_ids, data_root, None)


def _attempt(job: BuildJob) -> CandidateTestAttempt:
    if job.attempt is None or job.image_id is None or job.state != "succeeded":
        raise ValueError("Candidate tests require a successful build attempt")
    return CandidateTestAttempt(job.identifier, job.attempt, job.image_id)


def _review(
    plan: RuntimeBuildPlan,
    installed: TrialInstallation,
    recipe_ids: tuple[str, ...],
    data_root: Path,
    job: BuildJob | None,
) -> CandidateTestReview:
    if not recipe_ids or len(set(recipe_ids)) != len(recipe_ids):
        raise ValueError("Choose one or more distinct canonical recipe IDs")
    root = data_root.expanduser().resolve(strict=True)
    identity = data_root_identity(root)
    review = CandidateTestReview(
        BuildScope(plan.source.checkout, plan.prefix),
        plan.family,
        plan.release,
        plan.fingerprint,
        installed,
        root,
        identity,
        tuple(_review_recipe(plan, installed, root, name, job)[0] for name in recipe_ids),
        None if job is None else _attempt(job),
    )
    _require_download_scope(review)
    return review


def _review_recipe(
    plan: RuntimeBuildPlan,
    installation: TrialInstallation,
    data_root: Path,
    recipe_id: str,
    job: BuildJob | None,
    *,
    candidate_repairs: bool = True,
) -> tuple[CandidateRecipeTest, AttachedTrial | None]:
    instance_name(recipe_id)
    directory = plan.prefix / "app/recipes"
    if not (directory / recipe_id / "config/launch.json").is_file():
        raise ValueError(f"Choose a canonical recipe for {plan.family}: {recipe_id}")
    recipes = discover_recipes(
        directory, name=recipe_id, local=False, prefix=plan.prefix, bounded=True
    )
    recipe = recipes.get(recipe_id)
    if recipe is None or recipe.runtime_source.name != plan.family:
        raise ValueError(f"Choose a canonical recipe for {plan.family}: {recipe_id}")
    if job is None:
        attached = None
        config = canonical_trial_config(plan, recipe)
    else:
        try:
            attached = installed_trial_attachment(plan, job, recipe, data_root, installation)
        except OSError as error:
            raise ValueError(f"Cannot read the candidate attachment for {recipe_id}") from error
        config = attached.config
    try:
        versions = json.loads(plan.versions)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid candidate runtime version pins") from error
    observations = observe_trial_prerequisites(
        recipe,
        data_root,
        candidate_release=attached.key if attached is not None else None,
        candidate_versions=versions,
        approve_downloads=True,
        candidate_repairs=candidate_repairs,
    )
    if recipe.adapter == "strata" and (recipe.draft != "on" or recipe.vision != "cpu"):
        observations += (
            TrialPrerequisite(
                "blocked",
                "Unsupported Strata test features",
                "The local Strata verifier prepares the full draft and vision artifact set.",
            ),
        )
    return CandidateRecipeTest(
        recipe_id, recipe.draft, recipe.vision, tuple(sorted(config.items())), observations
    ), attached


def _require_approved_scope(
    review: CandidateTestReview, plan: RuntimeBuildPlan, job: BuildJob
) -> None:
    _require_build_scope(review, plan)
    if review.attempt is not None and _attempt(job) != review.attempt:
        raise ValueError("Successful build attempt changed; review candidate tests again")


def _matches_saved_mtp_observation(now: TrialPrerequisite, approved: TrialPrerequisite) -> bool:
    source = approved.download
    if not isinstance(source, StrataMtpDownload) or now.download != source:
        return False
    if now.action == "fetch" and now.path != source.path:
        # Recheck the donor against the saved approval, not the new conditional offer.
        return (approved.action == "local" and approved.path == now.path) or (
            approved.action == "fetch" and approved.path == source.path
        )
    return (
        now.action == approved.action
        and now.path == approved.path
        and (
            (
                approved.action == "fetch"
                and approved.summary == "Fetch MTP cache"
                and approved.detail == f"Fetch {source.repository}@{source.revision}"
            )
            or (
                approved.action == "local"
                and approved.summary == "Reuse prepared MTP draft"
                and approved.detail == str(approved.path)
            )
        )
    )


def _require_reviewed_recipe(
    review: CandidateTestReview, target: CandidateRecipeTest, plan: RuntimeBuildPlan, job: BuildJob
) -> AttachedTrial:
    current, attached = _review_recipe(
        plan,
        review.installation,
        review.data_root,
        target.recipe_id,
        job,
        candidate_repairs=review.repair_schema == 2,
    )
    observations_match = len(current.prerequisites) == len(target.prerequisites) and all(
        now == approved
        or _matches_saved_mtp_observation(now, approved)
        or (
            approved.action == "fetch"
            and now.action == "local"
            and now.download is not None
            and now.download == approved.download
        )
        for now, approved in zip(current.prerequisites, target.prerequisites, strict=True)
    )
    if not observations_match or replace(current, prerequisites=target.prerequisites) != target:
        raise ValueError(f"{target.recipe_id}: candidate test inputs changed; review them again")
    assert attached is not None
    return replace(attached, data_identity=review.data_root_identity, candidate_batch=True)


def _require_download_scope(review: CandidateTestReview) -> None:
    if any(not source.path.is_relative_to(review.data_root) for source in review.downloads):
        raise ValueError("Candidate download destination is outside the reviewed data directory")


def _require_local_inputs(review: CandidateTestReview) -> None:
    issues = tuple(
        item
        for target in review.recipes
        for item in target.prerequisites
        if item.blocks_verification
    )
    if any(item.action == "fetch-blocked" for item in issues):
        raise _CandidateStop(_Stop.BLOCKED_DOWNLOAD)
    if issues:
        raise _CandidateStop(_Stop.BLOCKED_INPUT)


def _journal_guard(scope: BuildScope, identifier: str) -> Path:
    return scope.job_directory(identifier) / "candidate-tests.lock"


def candidate_tests_active(scope: BuildScope, identifier: str) -> bool:
    """Observe the exact candidate journal's active writer; absence is not stop proof."""
    guard = _journal_guard(scope, identifier)
    if guard.parent.resolve() != guard.parent:
        raise _CandidateStop(_Stop.APPROVAL)
    return conflicting_flock({guard: False}) is not None


def _batch_payload(batch: CandidateTestBatch) -> bytes:
    record = asdict(batch)
    stop = _decode_stop(batch.stopped)
    record["stopped"] = stop
    record["stop_code"] = None if stop is None else _Stop(stop).name.lower()
    if batch.schema == 2:
        for recipe, saved_recipe in zip(
            batch.review.recipes, record["review"]["recipes"], strict=True
        ):
            for item, saved_item in zip(
                recipe.prerequisites, saved_recipe["prerequisites"], strict=True
            ):
                if item.download is not None:
                    saved_item["download"]["kind"] = _DOWNLOAD_KINDS[type(item.download)]
    for item in record["outcomes"]:
        outcome = _decode_outcome(item)
        item["detail"] = outcome.detail
        item["failure_code"] = (
            None
            if outcome.status == "passed" or outcome.detail is None
            else _VerificationDetail(outcome.detail).name.lower()
        )
    payload = json.dumps(record, default=os.fspath, separators=(",", ":")).encode()
    if len(payload) > MAX_METADATA_BYTES:
        raise ValueError("Candidate test approval exceeds the journal size limit")
    return payload


def _save_batch(
    batch: CandidateTestBatch, *, archive: CandidateTestBatch | None = None
) -> CandidateTestBatch:
    directory = batch.review.scope.job_directory(batch.identifier)
    if directory.resolve() != directory:
        raise ValueError(f"Redirected candidate test journal directory: {directory}")
    payload = _batch_payload(batch)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if archive is not None:
            name = f"candidate-tests-{archive.generation}.json"
            replace_private_record(descriptor, name, _batch_payload(archive))
        replace_private_record(descriptor, CANDIDATE_TEST_JOURNAL, payload)
    finally:
        os.close(descriptor)
    return batch


def _decode_attempt(value: dict[str, Any] | None) -> CandidateTestAttempt | None:
    return None if value is None else CandidateTestAttempt(**value)


_DOWNLOAD_KINDS = {
    StrataDownload: "strata-file",
    StrataMtpDownload: "strata-mtp",
    ComfyCheckpointDownload: "comfyui-checkpoint",
    Exl3Download: "exl3-file",
}


def _decode_download(value: dict[str, Any], schema: int) -> CandidateDownload:
    fields = {**value, "path": Path(value["path"])}
    kind = fields.pop("kind") if schema == 2 else "strata-file"
    match kind:
        case "strata-file":
            return StrataDownload(**fields)
        case "strata-mtp":
            return StrataMtpDownload(**fields)
        case "comfyui-checkpoint":
            return ComfyCheckpointDownload(
                **{**fields, "checkpoint": Checkpoint(**fields["checkpoint"])}
            )
        case "exl3-file":
            return Exl3Download(**fields)
        case _:
            raise ValueError("Invalid candidate download kind")


def _decode_prerequisite(value: dict[str, Any], schema: int) -> TrialPrerequisite:
    item = {**value, "path": None if value["path"] is None else Path(value["path"])}
    if item["download"] is not None:
        item["download"] = _decode_download(item["download"], schema)
    return TrialPrerequisite(**item)


def _decode_recipe(value: dict[str, Any], schema: int) -> CandidateRecipeTest:
    return CandidateRecipeTest(
        recipe_id=instance_name(value["recipe_id"]),
        draft=value["draft"],
        vision=value["vision"],
        config_sha256=tuple(tuple(item) for item in value["config_sha256"]),
        prerequisites=tuple(_decode_prerequisite(item, schema) for item in value["prerequisites"]),
    )


def _decode_outcome(value: dict[str, Any]) -> CandidateTestOutcome:
    outcome = CandidateTestOutcome(
        instance_name(value["recipe_id"]), value["status"], value["detail"]
    )
    if outcome.status == "failed":
        detail = (
            outcome.detail
            if outcome.detail
            in (_VerificationDetail.CLEANUP_UNCONFIRMED, _VerificationDetail.FAILED_STOPPED)
            else _VerificationDetail.LEGACY_FAILURE
        )
    elif outcome.status == "passed" and outcome.detail == _VerificationDetail.EXISTING:
        detail = _VerificationDetail.EXISTING
    elif outcome.status == "running" and outcome.detail is not None:
        detail = _VerificationDetail.CLEANUP_UNCONFIRMED
    else:
        detail = None
    return replace(outcome, detail=detail)


def _decode_stop(value: object) -> str | None:
    if value is None:
        return None
    return str(value) if value in tuple(_Stop) else _Stop.APPROVAL


def _valid_outcome(batch: CandidateTestBatch, outcome: CandidateTestOutcome) -> bool:
    pending = outcome.recipe_id in batch.pending
    if outcome.status == "unrun":
        return pending and batch.review.retry_of is None
    if batch.attempt is None:
        return False
    if outcome.status == "running":
        return batch.reconcile_required and batch.pending[:1] == (outcome.recipe_id,)
    if outcome.status == "failed":
        if outcome.detail == _VerificationDetail.CLEANUP_UNCONFIRMED:
            return batch.reconcile_required and not pending
        return not pending or batch.review.retry_of is not None
    return outcome.status == "passed" and not pending


def read_candidate_tests(scope: BuildScope, identifier: str) -> CandidateTestBatch:
    """Read the durable test approval and outcomes beside the related build job."""
    plan, _ = read_runtime_build(scope, identifier)
    directory = scope.job_directory(identifier)
    try:
        value = json.loads(read_bounded_record(directory / CANDIDATE_TEST_JOURNAL))
        reviewed = value["review"]
        schema = value["schema"]
        if not isinstance(value["pending"], list):
            raise ValueError("Invalid pending recipe list")
        batch = CandidateTestBatch(
            identifier=value["identifier"],
            generation=value["generation"],
            review=CandidateTestReview(
                scope=BuildScope(**{name: Path(path) for name, path in reviewed["scope"].items()}),
                family=reviewed["family"],
                release=reviewed["release"],
                plan_sha256=reviewed["plan_sha256"],
                installation=TrialInstallation(**reviewed["installation"]),
                data_root=Path(reviewed["data_root"]),
                data_root_identity=tuple(reviewed["data_root_identity"]),
                recipes=tuple(_decode_recipe(item, schema) for item in reviewed["recipes"]),
                attempt=_decode_attempt(reviewed["attempt"]),
                retry_of=reviewed["retry_of"],
                repair_schema=reviewed.get("repair_schema", 1),
                replace_sha256=reviewed.get("replace_sha256"),
            ),
            attempt=_decode_attempt(value["attempt"]),
            outcomes=tuple(_decode_outcome(item) for item in value["outcomes"]),
            pending=tuple(value["pending"]),
            stopped=_decode_stop(value["stopped"]),
            reconcile_required=value["reconcile_required"],
            schema=schema,
            progress=tuple(value.get("progress", ())),
        )
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("Invalid candidate test journal") from error
    review = batch.review
    targets = tuple(target.recipe_id for target in review.recipes)
    outcome_ids = tuple(item.recipe_id for item in batch.outcomes)
    if (
        type(batch.schema) is not int
        or batch.schema not in (1, 2)
        or not isinstance(value.get("progress", []), list)
        or len(batch.progress) > 16
        or any(not isinstance(line, str) or len(line) > 180 for line in batch.progress)
        or type(review.repair_schema) is not int
        or review.repair_schema != batch.schema
        or batch.identifier != identifier
        or not isinstance(batch.generation, str)
        or not re.fullmatch(r"[a-f0-9]{32}", batch.generation)
        or (
            review.retry_of is not None
            and (
                not isinstance(review.retry_of, str)
                or not re.fullmatch(r"[a-f0-9]{32}", review.retry_of)
                or review.attempt is None
            )
        )
        or (
            review.replace_sha256 is not None
            and (
                not isinstance(review.replace_sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", review.replace_sha256)
                or review.retry_of is not None
                or review.attempt is None
            )
        )
        or review.scope != scope
        or (review.plan_sha256, review.family, review.release)
        != (plan.fingerprint, plan.family, plan.release)
        or not review.data_root.is_absolute()
        or len(review.data_root_identity) != 2
        or any(type(part) is not int for part in review.data_root_identity)
        or not targets
        or len(set(targets)) != len(targets)
        or len(set(outcome_ids)) != len(outcome_ids)
        or not set(targets).issubset(outcome_ids)
        or (review.retry_of is None and review.replace_sha256 is None and targets != outcome_ids)
        or batch.pending != tuple(target for target in targets if target in batch.pending)
        or type(batch.reconcile_required) is not bool
        or any(not _valid_outcome(batch, item) for item in batch.outcomes)
        or (review.attempt is not None and batch.attempt != review.attempt)
        or (batch.attempt is not None and batch.attempt.identifier != identifier)
    ):
        raise ValueError("Invalid candidate test journal scope")
    return batch


def _require_build_scope(review: CandidateTestReview, plan: RuntimeBuildPlan) -> None:
    if (review.plan_sha256, review.family, review.release) != (
        plan.fingerprint,
        plan.family,
        plan.release,
    ):
        raise ValueError("Build plan digest changed; review candidate tests again")
    if review_trial_installation(plan) != review.installation:
        raise ValueError("Launcher installation changed; review candidate tests again")
    require_data_root(review.data_root, review.data_root_identity)


def approve_candidate_tests(
    review: CandidateTestReview, *, identifier: str | None = None
) -> CandidateTestBatch:
    """Record approval beside a build without running the build, repairs, or tests."""
    _require_download_scope(review)
    if review.attempt is not None:
        if identifier is not None and identifier != review.attempt.identifier:
            raise ValueError("Choose the reviewed successful build attempt")
        identifier = review.attempt.identifier
    if identifier is None:
        raise ValueError("Provide the approved build job for the reviewed build plan")
    scope = review.scope
    # Do not create a journal guard for an unknown build job.
    read_runtime_build(scope, identifier)
    with (
        file_guard(_journal_guard(scope, identifier), exclusive=True),
        trial_guard(scope.prefix, exclusive=False),
        file_guard(scope.prefix / ".install.lock", exclusive=False),
    ):
        plan, job = read_runtime_build(scope, identifier)
        _require_build_scope(review, plan)
        if review.attempt is not None and review.attempt != _attempt(job):
            raise ValueError("Successful build attempt changed; review candidate tests again")
        require_candidate_test_admission(scope, job)
        recipes = tuple(target.recipe_id for target in review.recipes)
        outcomes = tuple(CandidateTestOutcome(name, "unrun") for name in recipes)
        if review.retry_of is not None or review.replace_sha256 is not None:
            prior = read_candidate_tests(scope, identifier)
            if review.retry_of is not None:
                if review != review_candidate_test_retry(prior):
                    raise ValueError(
                        "Candidate retry review is stale; review the failed recipes again"
                    )
                outcomes = prior.outcomes
            else:
                if review != review_candidate_tests(
                    scope.prefix / "app",
                    scope,
                    identifier,
                    recipes,
                    review.data_root,
                    replace_batch=prior,
                ):
                    raise ValueError(
                        "Candidate test review is stale; review the selected recipes again"
                    )
                outcomes = (
                    tuple(
                        item
                        for item in prior.outcomes
                        if item.recipe_id not in recipes and item.status in ("passed", "failed")
                    )
                    + outcomes
                )
            with (
                data_guard(
                    review.data_root, exclusive=True, expected_identity=review.data_root_identity
                ),
                _execution_root(review) as directory,
            ):
                if _read_execution(directory) is not None:
                    raise _CandidateStop(_Stop.RECONCILE)
                os.fsync(directory)
                return _save_batch(
                    CandidateTestBatch(
                        identifier,
                        uuid4().hex,
                        review,
                        review.attempt,
                        outcomes,
                        recipes,
                        schema=review.repair_schema,
                    ),
                    archive=prior,
                )
        if (scope.job_directory(identifier) / CANDIDATE_TEST_JOURNAL).exists():
            raise ValueError("This build already has an approved candidate test batch")
        return _save_batch(
            CandidateTestBatch(
                identifier,
                uuid4().hex,
                review,
                review.attempt,
                outcomes,
                recipes,
                schema=review.repair_schema,
            )
        )


def review_candidate_test_retry(batch: CandidateTestBatch) -> CandidateTestReview:
    """Review only confirmed failures, without widening the original recipe scope."""
    review = batch.review
    if batch.attempt is None or batch.reconcile_required or batch.pending:
        raise ValueError("Finish or reconcile the approved candidate work before retrying")
    prior = {target.recipe_id: target for target in review.recipes}
    failed = tuple(
        item.recipe_id
        for item in batch.outcomes
        if item.status == "failed" and item.recipe_id in prior
    )
    if not failed:
        raise ValueError("No failed candidate recipes to retry")
    retry = review_candidate_tests(
        review.scope.prefix / "app", review.scope, batch.identifier, failed, review.data_root
    )
    if (
        replace(
            retry,
            recipes=review.recipes,
            attempt=review.attempt,
            retry_of=review.retry_of,
            repair_schema=review.repair_schema,
            replace_sha256=review.replace_sha256,
        )
        != review
        or retry.attempt != batch.attempt
        or any(
            replace(target, prerequisites=prior[target.recipe_id].prerequisites)
            != prior[target.recipe_id]
            for target in retry.recipes
        )
    ):
        raise ValueError("Candidate retry scope changed; leave the approved results intact")
    return replace(retry, retry_of=batch.generation)


def _record_outcome(
    batch: CandidateTestBatch, outcome: CandidateTestOutcome, *, reconcile_required: bool = False
) -> CandidateTestBatch:
    pending = batch.pending
    if outcome.status != "running":
        pending = tuple(name for name in pending if name != outcome.recipe_id)
    return _save_batch(
        replace(
            batch.with_stage(f"{outcome.recipe_id}: {outcome.status}"),
            outcomes=tuple(
                outcome if item.recipe_id == outcome.recipe_id else item for item in batch.outcomes
            ),
            pending=pending,
            reconcile_required=reconcile_required,
            stopped=None,
        )
    )


def run_candidate_tests(
    batch: CandidateTestBatch, *, noninteractive: bool = False
) -> CandidateTestResult:
    """Run the saved pending targets; never resolve, rebuild, adopt, or widen scope."""
    scope, identifier = batch.review.scope, batch.identifier
    try:
        with file_guard(_journal_guard(scope, identifier), exclusive=True) as journal:
            current = read_candidate_tests(scope, identifier)
            if current != batch:
                raise ValueError("Candidate test batch changed; reopen the saved approval")
            if batch.reconcile_required:
                raise _CandidateStop(_Stop.RECONCILE)
            if batch.pending:
                with retain_trial_guards(journal):
                    batch = _run_pending(batch, noninteractive=noninteractive)
    except _CandidateStop as error:
        return CandidateTestResult(batch.attempt, batch.outcomes, error.reason)
    except _SCOPE_ERRORS:
        return CandidateTestResult(batch.attempt, batch.outcomes, _Stop.APPROVAL)
    return CandidateTestResult(batch.attempt, batch.outcomes, batch.stopped)


def _inspect_approved_target(
    review: CandidateTestReview,
    target: CandidateRecipeTest,
    plan: RuntimeBuildPlan,
    job: BuildJob,
    attempt: CandidateTestAttempt,
) -> AttachedTrial:
    _require_approved_scope(review, plan, job)
    attached = _require_reviewed_recipe(review, target, plan, job)
    _, inspected = inspect_runtime_build_result(
        review.scope, attempt.identifier, for_trial=True, verification=attached.verification
    )
    live_plan, live_job = read_successful_runtime_build(review.scope, attempt.identifier)
    if _attempt(inspected) != attempt or live_job != inspected:
        raise ValueError("Successful build attempt changed; review candidate tests again")
    _require_approved_scope(review, live_plan, live_job)
    return _require_reviewed_recipe(review, target, live_plan, live_job)


@contextmanager
def _execution_root(review: CandidateTestReview) -> Iterator[int]:
    directory = os.open(review.data_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != review.data_root_identity:
            raise _CandidateStop(_Stop.SCOPE)
        require_data_root(review.data_root, review.data_root_identity)
        yield directory
    finally:
        os.close(directory)


def _read_execution(directory: int) -> dict[str, Any] | None:
    try:
        value = json.loads(
            read_private_record(directory, CANDIDATE_TEST_EXECUTION_RECORD, max_bytes=16 * 1024)
        )
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise _CandidateStop(_Stop.RECONCILE)
    return value


def _execution(batch: CandidateTestBatch, recipe_id: str) -> dict[str, object]:
    if batch.attempt is None:
        raise _CandidateStop(_Stop.RECONCILE)
    review = batch.review
    return {
        "schema": 1,
        "scope": {key: os.fspath(path) for key, path in asdict(review.scope).items()},
        "attempt": asdict(batch.attempt),
        "generation": batch.generation,
        "recipe_id": recipe_id,
        "data_root": str(review.data_root),
        "data_root_identity": list(review.data_root_identity),
        "installation": review.installation.stamp,
        "plan_sha256": review.plan_sha256,
    }


def _write_execution(directory: int, execution: dict[str, object], state: str) -> None:
    payload = json.dumps({"execution": execution, "state": state}, separators=(",", ":")).encode()
    if len(payload) > 16 * 1024:
        raise _CandidateStop(_Stop.SCOPE)
    replace_private_record(directory, CANDIDATE_TEST_EXECUTION_RECORD, payload)


def _require_clear_candidate_root(batch: CandidateTestBatch, directory: int) -> None:
    if _read_execution(directory) is not None:
        raise _CandidateStop(_Stop.ROOT_BUSY)
    os.fsync(directory)
    # Older approvals can have an unresolved journal without a root execution record.
    review = batch.review
    jobs = review.scope.prefix / JOB_DIRECTORY
    if jobs.resolve() != jobs:
        raise _CandidateStop(_Stop.ROOT_BUSY)
    for job in jobs.iterdir():
        if job.name == batch.identifier or not re.fullmatch(r"[a-f0-9]{32}", job.name):
            continue
        try:
            value = json.loads(read_bounded_record(job / CANDIDATE_TEST_JOURNAL))
        except FileNotFoundError:
            continue
        if value["reconcile_required"] is not False and (
            value["review"]["data_root"] == str(review.data_root)
            or value["review"]["data_root_identity"] == list(review.data_root_identity)
        ):
            raise _CandidateStop(_Stop.ROOT_BUSY)


def _finish_execution(
    batch: CandidateTestBatch, directory: int, recipe_id: str, state: Literal["passed", "failed"]
) -> CandidateTestBatch:
    current = next(item for item in batch.outcomes if item.recipe_id == recipe_id)
    if batch.reconcile_required and current.status == "running" and recipe_id in batch.pending:
        batch = _record_outcome(
            batch,
            CandidateTestOutcome(
                recipe_id, state, _VerificationDetail.FAILED_STOPPED if state == "failed" else None
            ),
        )
    elif batch.reconcile_required or current.status != state or recipe_id in batch.pending:
        raise _CandidateStop(_Stop.RECONCILE)
    else:
        # A visible journal rename may not have been synced before the previous interruption.
        batch = _save_batch(replace(batch, stopped=None))
    _retire_execution(directory)
    return batch


def _retire_execution(directory: int) -> None:
    try:
        os.unlink(CANDIDATE_TEST_EXECUTION_RECORD, dir_fd=directory)
        os.fsync(directory)
    except OSError as error:
        raise _CandidateStop(_Stop.RECONCILE) from error


def _restore_prelaunch(
    batch: CandidateTestBatch, directory: int, recipe_id: str
) -> CandidateTestBatch:
    if recipe_id not in batch.pending:
        raise _CandidateStop(_Stop.RECONCILE)
    current = next(item for item in batch.outcomes if item.recipe_id == recipe_id)
    previous = (
        CandidateTestOutcome(recipe_id, "unrun")
        if batch.review.retry_of is None
        else CandidateTestOutcome(recipe_id, "failed", _VerificationDetail.FAILED_STOPPED)
    )
    if current.status == "running" and batch.reconcile_required:
        batch = _save_batch(
            replace(
                batch,
                outcomes=tuple(previous if item == current else item for item in batch.outcomes),
                stopped=None,
                reconcile_required=False,
            )
        )
    elif batch.reconcile_required or current.status != previous.status:
        raise _CandidateStop(_Stop.RECONCILE)
    else:
        batch = _save_batch(replace(batch, stopped=None))
    _retire_execution(directory)
    return batch


def candidate_recovery_pending(batch: CandidateTestBatch) -> bool:
    """Read whether this batch still owns a root execution record, without taking a writer lock."""
    if batch.reconcile_required or batch.attempt is None:
        return batch.reconcile_required
    with _execution_root(batch.review) as directory:
        record = _read_execution(directory)
    return record is not None and any(
        record.get("execution") == _execution(batch, item.recipe_id) for item in batch.outcomes
    )


def reconcile_candidate_tests(batch: CandidateTestBatch) -> CandidateTestBatch:
    """Recover exact pre-launch or stopped evidence without running the batch."""
    review = batch.review
    with (
        file_guard(_journal_guard(review.scope, batch.identifier), exclusive=True),
        data_guard(review.data_root, exclusive=True, expected_identity=review.data_root_identity),
        _execution_root(review) as directory,
    ):
        if read_candidate_tests(review.scope, batch.identifier) != batch:
            raise _CandidateStop(_Stop.APPROVAL)
        record = _read_execution(directory)
        for item in batch.outcomes:
            execution = _execution(batch, item.recipe_id)
            if record == {"execution": execution, "state": "prepared"}:
                return _restore_prelaunch(batch, directory, item.recipe_id)
            for state in ("passed", "failed"):
                if record == {"execution": execution, "state": state}:
                    return _finish_execution(batch, directory, item.recipe_id, state)
        raise _CandidateStop(_Stop.RECONCILE)


def _preflight_attachment(
    review: CandidateTestReview,
    target: CandidateRecipeTest,
    attached: AttachedTrial,
    *,
    repair: bool,
) -> TrialHandoff:
    downloads = tuple(
        item.download
        for item in target.prerequisites
        if repair and item.action == "fetch" and item.download is not None
    )
    handoff = observe_trial_attachment(
        review.scope.prefix / "app",
        attached,
        approved_downloads=downloads,
        candidate_repairs=review.repair_schema == 2,
        verify_prepared_inputs=repair,
    )
    require_data_root(review.data_root, review.data_root_identity)
    if handoff.blockers or (
        not handoff.verification_current and handoff.verification_action is None
    ):
        raise _CandidateStop(_Stop.ATTACHMENT)
    return handoff


def _run_recipe(
    batch: CandidateTestBatch,
    target: CandidateRecipeTest,
    attached: AttachedTrial,
    handoff: TrialHandoff,
    data: int,
    directory: int,
) -> CandidateTestBatch:
    if handoff.verification_current:
        return _record_outcome(
            batch, CandidateTestOutcome(target.recipe_id, "passed", _VerificationDetail.EXISTING)
        )
    assert handoff.verification_action is not None
    execution = _execution(batch, target.recipe_id)
    _write_execution(directory, execution, "prepared")
    batch = _record_outcome(
        batch, CandidateTestOutcome(target.recipe_id, "running"), reconcile_required=True
    )
    try:
        _write_execution(directory, execution, "running")
    except OSError, KeyboardInterrupt:
        # A failed directory sync can leave the rename visible even though nothing started.
        _write_execution(directory, execution, "prepared")
        raise
    state: Literal["passed", "failed"]
    try:
        attached.verify(handoff.verification_action, data=data)
    except TrialPreflightRefusal as error:
        require_data_root(batch.review.data_root, batch.review.data_root_identity)
        _write_execution(directory, execution, "prepared")
        _restore_prelaunch(batch, directory, target.recipe_id)
        raise _CandidateStop(_Stop.PREFLIGHT) from error
    except StoppedTrialFailure:
        state = "failed"
    except (*_SCOPE_ERRORS, KeyboardInterrupt):
        return _record_outcome(
            batch,
            CandidateTestOutcome(
                target.recipe_id, "running", _VerificationDetail.CLEANUP_UNCONFIRMED
            ),
            reconcile_required=True,
        )
    else:
        # Successful verification includes retiring all of its owned smoke containers.
        state = "passed"
    require_data_root(batch.review.data_root, batch.review.data_root_identity)
    _write_execution(directory, execution, state)
    return _finish_execution(batch, directory, target.recipe_id, state)


def _prepare_smoke_checkpoint(
    review: CandidateTestReview,
    source: ComfyCheckpointDownload,
    attached: AttachedTrial,
    *,
    allow_download: bool,
) -> None:
    root = review.data_root
    checkpoint = load_smoke_checkpoint(
        attached.recipe.directory,
        lock_sha256=attached.config["models.lock.json"],
    )
    if checkpoint != source.checkpoint or checkpoint.path(root) != source.path:
        raise ValueError("ComfyUI smoke checkpoint changed after approval")
    prepare_checkpoint(
        checkpoint,
        root,
        verification_prefix=review.scope.prefix,
        allow_download=allow_download,
        data_identity=review.data_root_identity,
    )


def _repair_source(
    review: CandidateTestReview,
    source: CandidateDownload,
    attached: AttachedTrial,
    data: int,
) -> None:
    root, identity = review.data_root, review.data_root_identity
    require_data_root(root, identity)
    if isinstance(source, StrataDownload):
        fetch_strata_source(root, source, identity=identity)
    elif isinstance(source, Exl3Download):
        fetch_locked_file(
            root,
            source.path,
            source.repository,
            source.revision,
            source.filename,
            source.size_bytes,
            source.checksum,
            source.checksum_kind,
            identity=identity,
            stage_outside_bundle=True,
        )
    elif isinstance(source, ComfyCheckpointDownload):
        _prepare_smoke_checkpoint(review, source, attached, allow_download=True)
    else:
        image_id = attached.job.image_id
        if image_id is None:
            raise ValueError("MTP repair requires an immutable build image")
        scripts = attached.recipe.runtime_source / "scripts"
        run_trial_process(
            [
                sys.executable,
                str(scripts / "prepare_models.py"),
                "--recipe",
                str(attached.recipe.directory),
                "--models",
                str(root),
                "--runtime-image",
                image_id,
                "--model-lock-sha256",
                attached.config["models.lock.json"],
                "--fetch-mtp-source",
                source.strata_source_sha256,
                *([] if trial_sudo_interactive() else ["--non-interactive"]),
            ],
            env={
                **os.environ,
                "LLM_RECIPES_RUNTIME": str(review.scope.prefix),
                "LLM_RECIPES_TRIAL_DATA_GUARD": ":".join(str(value) for value in (data, *identity)),
            },
            child_fds=(data,),
        )
    require_data_root(root, identity)


def _verify_reusable_exl3_sources(
    review: CandidateTestReview,
    target: CandidateRecipeTest,
    attached: AttachedTrial,
) -> None:
    bundles = {
        item.download.path.parent
        for item in target.prerequisites
        if isinstance(item.download, Exl3Download)
    }
    if not bundles:
        return
    for kind, spec in attached.metadata()["model_locks"][target.recipe_id].items():
        if kind not in ("target", "draft"):
            continue
        folder = source_path(review.data_root, spec)
        if folder in bundles:
            inspect_source(folder, spec, verify=True, allow_missing=True)


def _read_mtp_converter_hashes(image_id: str) -> dict[str, str]:
    paths = [str(TOOLS_DIRECTORY / name) for name in MTP_CONVERTERS]
    output = docker_query(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--entrypoint",
        "sha256sum",
        image_id,
        *paths,
    )
    hashes = {}
    for line in output.splitlines():
        digest, separator, path = line.partition("  ")
        if (
            not separator
            or path not in paths
            or path in hashes
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("Invalid MTP converter hash evidence from the build image")
        hashes[path] = digest
    if hashes.keys() != set(paths):
        raise ValueError("Incomplete MTP converter hash evidence from the build image")
    return {name: hashes[path] for name, path in zip(MTP_CONVERTERS, paths, strict=True)}


def _verify_mtp_inputs(
    review: CandidateTestReview,
    attachments: dict[CandidateRecipeTest, AttachedTrial],
    image_id: str,
) -> dict[StrataMtpDownload, CandidateRecipeTest]:
    items = [
        (target, attached, item, item.download)
        for target, attached in attachments.items()
        for item in target.prerequisites
        if isinstance(item.download, StrataMtpDownload)
    ]
    if not items:
        return {}
    tool = docker_query(
        "run", "--rm", "--pull=never", "--network=none", "--entrypoint", "cat", image_id, FETCH_TOOL
    )
    converters = _read_mtp_converter_hashes(image_id)
    try:
        versions = json.loads(items[0][1].plan.versions)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid MTP build version pins") from error
    tools = {"llama_cpp": versions["sources"].get("llama_cpp"), **converters}
    pins: dict[StrataMtpDownload, StrataMtpPins] = {}
    fetches: dict[StrataMtpDownload, CandidateRecipeTest] = {}
    for target, attached, item, source in items:
        if source not in pins:
            tensors = reviewed_tensor_hashes(tool, source.repository, source.revision)
            pins[source] = StrataMtpPins(tensors, tools)
        if verify_candidate_mtp(
            attached.recipe, review.data_root, attached.key, versions, item, pins[source]
        ):
            fetches.setdefault(source, target)
    return fetches


def _run_pending(batch: CandidateTestBatch, *, noninteractive: bool) -> CandidateTestBatch:
    review, identifier = batch.review, batch.identifier
    scope = review.scope
    targets = tuple(target for target in review.recipes if target.recipe_id in batch.pending)
    pending_review = replace(review, recipes=targets)
    stopped: _Stop | None = None
    phase = _Stop.SCOPE
    try:
        _require_local_inputs(pending_review)
        downloads = pending_review.downloads
        plan, job = read_successful_runtime_build(scope, identifier)
        _require_approved_scope(review, plan, job)
        attempt = _attempt(job)
        if batch.attempt is not None and attempt != batch.attempt:
            raise _CandidateStop(_Stop.SCOPE)
        with (
            trial_sudo_mode(noninteractive=noninteractive),
            trial_guard(scope.prefix, exclusive=False) as trial,
            file_guard(
                plan.source.registry / f"{plan.family}-upgrade.lock", exclusive=True
            ) as family,
            file_guard(scope.prefix / ".install.lock", exclusive=False) as installation,
            (
                comfyui_data_guard(review.data_root, exclusive=True)
                if plan.family == "comfyui"
                else nullcontext()
            ) as comfyui,
            data_guard(
                review.data_root, exclusive=True, expected_identity=review.data_root_identity
            ) as data,
            _execution_root(review) as directory,
            retain_trial_guards(
                trial, family, installation, *((comfyui,) if comfyui is not None else ()), data
            ),
        ):
            plan, job = read_successful_runtime_build(scope, identifier)
            _require_approved_scope(review, plan, job)
            if _attempt(job) != attempt:
                raise _CandidateStop(_Stop.SCOPE)
            require_candidate_admission(scope, job)
            _require_clear_candidate_root(batch, directory)
            require_no_interrupted_jobs(scope.prefix, review.data_root)
            phase = _Stop.AUTHENTICATION
            if noninteractive:
                if subprocess.run(
                    ["sudo", "-n", "-v"], stdin=subprocess.DEVNULL, check=False
                ).returncode:
                    raise _CandidateStop(_Stop.AUTHENTICATION)
            else:
                refresh_sudo_ticket()
            if downloads:
                phase = _Stop.SCOPE
                _inspect_approved_target(review, targets[0], plan, job, attempt)
                phase = _Stop.ATTACHMENT
                verified_strata: set[StrataDownload] = set()
                mtp_attachments = {}
                for target in targets:
                    attached = _require_reviewed_recipe(review, target, plan, job)
                    mtp_attachments[target] = attached
                    _preflight_attachment(review, target, attached, repair=True)
                    phase = _Stop.DOWNLOAD
                    for item in target.prerequisites:
                        source = item.download
                        if isinstance(source, StrataDownload) and source not in verified_strata:
                            try:
                                verify_strata_source(source.path, source.size_bytes, source.sha256)
                            except FileNotFoundError:
                                if item.action != "fetch":
                                    raise
                            else:
                                verified_strata.add(source)
                    _verify_reusable_exl3_sources(review, target, attached)
                    phase = _Stop.ATTACHMENT
                if batch.attempt is None:
                    batch = _save_batch(replace(batch, attempt=attempt))
                phase = _Stop.DOWNLOAD
                mtp_fetches = _verify_mtp_inputs(review, mtp_attachments, attempt.image_id)
                for index, source in enumerate(downloads, 1):
                    if isinstance(source, StrataMtpDownload) and source not in mtp_fetches:
                        continue
                    phase = _Stop.SCOPE
                    _require_approved_scope(review, plan, job)
                    attachments = {
                        target: _require_reviewed_recipe(review, target, plan, job)
                        for target in targets
                    }
                    owner = (
                        mtp_fetches[source]
                        if isinstance(source, StrataMtpDownload)
                        else next(
                            target
                            for target in targets
                            if any(
                                item.action == "fetch" and item.download == source
                                for item in target.prerequisites
                            )
                        )
                    )
                    phase = _Stop.DOWNLOAD
                    stage = f"Repair {index}/{len(downloads)}: {source.path.name}"
                    batch = _save_batch(batch.with_stage(stage))
                    _repair_source(review, source, attachments[owner], data)
            for target in targets:
                phase = _Stop.SCOPE
                attached = _inspect_approved_target(review, target, plan, job, attempt)
                if batch.attempt is None:
                    batch = _save_batch(replace(batch, attempt=attempt))
                for item in target.prerequisites:
                    if item.action == "local" and isinstance(
                        item.download, ComfyCheckpointDownload
                    ):
                        phase = _Stop.DOWNLOAD
                        _prepare_smoke_checkpoint(
                            review, item.download, attached, allow_download=False
                        )
                phase = _Stop.ATTACHMENT
                stage = f"Check inputs and prepare: {target.recipe_id}"
                batch = _save_batch(batch.with_stage(stage))
                handoff = _preflight_attachment(review, target, attached, repair=False)
                if not downloads and not handoff.verification_current:
                    phase = _Stop.BLOCKED_INPUT
                    _verify_mtp_inputs(review, {target: attached}, attempt.image_id)
                phase = _Stop.RESULT
                batch = _run_recipe(batch, target, attached, handoff, data, directory)
                if batch.reconcile_required:
                    stopped = _Stop.RECONCILE
                    break
    except (*_SCOPE_ERRORS, KeyboardInterrupt) as error:
        # A failed result publication must not erase the durable running marker.
        batch = read_candidate_tests(scope, identifier)
        if batch.reconcile_required:
            stopped = _Stop.RECONCILE
        elif isinstance(error, _CandidateStop):
            stopped = error.reason
        else:
            stopped = _Stop.INTERRUPTED if isinstance(error, KeyboardInterrupt) else phase
    return _save_batch(replace(batch, stopped=stopped))
