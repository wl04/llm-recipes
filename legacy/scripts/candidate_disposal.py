"""Prove and discard an unattached standalone image without removing its evidence."""

import json
import re
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from candidate_admission import (
    inspect_candidate_image,
    read_candidate_creation,
    record_candidate_disposal,
)
from candidate_trial_retirement import TrialRetirement, review_trials
from docker_endpoint import DockerEngine
from launcher import discover_recipes
from lifecycle_locks import (
    conflicting_flock,
    file_guard,
    require_data_root,
    trial_guard,
    trial_guard_path,
)
from pinned_docker import BoundDocker, approved_docker, docker_object, image_path
from pinned_runtime_jobs import JOB_DIRECTORY as PINNED_JOBS
from pinned_runtime_jobs import list_pinned_jobs
from preparation_jobs import read_job
from private_records import read_bounded_record
from runtime_build_jobs import JOB_DIRECTORY as BUILD_JOBS
from runtime_build_jobs import (
    BuildJob,
    BuildScope,
    read_runtime_build,
    read_successful_runtime_build,
)
from runtime_build_plan import FAMILIES, MAX_PLAN_BYTES, RuntimeBuildPlan
from runtime_candidate_tests import (
    CANDIDATE_TEST_EXECUTION_RECORD,
    CANDIDATE_TEST_JOURNAL,
    CandidateTestBatch,
    candidate_tests_active,
    read_candidate_tests,
)
from runtime_selection import immutable_image, read_selection
from serving_engines import serving_creations


@dataclass(frozen=True)
class CandidateDisposal:
    scope: BuildScope
    registry: Path
    job: BuildJob
    image: str
    engine: DockerEngine
    daemon: str
    proof: str
    trial_paths: tuple[Path, ...] = ()
    trial_bytes: int = 0


def _candidate(scope: BuildScope, job_id: str, attempt: str) -> CandidateDisposal:
    plan, job = read_successful_runtime_build(scope, job_id)
    if job.attempt != attempt or job.image_id is None:
        raise ValueError("The reviewed successful candidate attempt changed")
    try:
        creation = read_candidate_creation(scope, job)
    except FileNotFoundError as error:
        raise ValueError(
            "No durable candidate creation ownership receipt; keep the image"
        ) from error
    return CandidateDisposal(
        scope,
        plan.source.registry,
        job,
        job.image_id,
        creation.engine,
        creation.daemon,
        creation.proof,
    )


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _entries(root: Path) -> tuple[Path, ...]:
    if root.resolve() != root:
        raise ValueError(f"Redirected candidate consumer store: {root}")
    try:
        return tuple(sorted(root.iterdir()))
    except FileNotFoundError:
        return ()


def _jobs(root: Path) -> Iterator[Path]:
    for entry in _entries(root):
        if not re.fullmatch(r"[0-9a-f]{32}", entry.name) or not stat.S_ISDIR(entry.lstat().st_mode):
            raise ValueError(f"Unrecognized candidate consumer job: {entry}")
        yield entry


def require_no_canonical_candidate_references(
    application: Path, prefix: Path, images: tuple[str, ...]
) -> None:
    """Reject exact or ambiguous canonical references while holding the installation guard."""
    directory = application / "recipes"
    digests = {image.removeprefix("sha256:") for image in images}
    # Enumerate explicitly: a glob can skip inaccessible recipe directories.
    for entry in _entries(directory):
        mode = entry.lstat().st_mode
        if stat.S_ISREG(mode):
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Unrecognized canonical recipe directory: {entry}")
        config = entry / "config"
        if not _exists(config):
            continue
        if not stat.S_ISDIR(config.lstat().st_mode):
            raise ValueError(f"Unrecognized canonical recipe config: {config}")
        if not _exists(config / "launch.json"):
            continue
        recipe = discover_recipes(
            directory, name=entry.name, local=False, prefix=prefix, bounded=True
        )[entry.name]
        reference = recipe.image.lower().removeprefix("sha256:")
        if reference in digests:
            raise ValueError(f"Canonical recipe uses the image: {entry.name}")
        if re.fullmatch(r"[0-9a-f]{1,63}", reference) and any(
            digest.startswith(reference) for digest in digests
        ):
            raise ValueError(f"Ambiguous canonical image reference: {entry.name}")


def _check_selections(prefix: Path, image: str) -> None:
    for entry in _entries(prefix / "selections"):
        if entry.suffix != ".json" or not stat.S_ISREG(entry.lstat().st_mode):
            raise ValueError(f"Unrecognized managed selection: {entry}")
        selection = read_selection(prefix, entry.stem)
        if selection and image in (
            selection.baseline.image,
            *(item.pin.image for item in selection.entries),
        ):
            raise ValueError(f"Managed selection or predecessor uses the image: {entry.stem}")


def _check_build_histories(candidate: CandidateDisposal) -> CandidateTestBatch | None:
    owned_batch = None
    prefix, image = candidate.scope.prefix, candidate.image
    # The full build store is prefix-scoped. The persisted plan identifies each job's checkout.
    for entry in _jobs(prefix / BUILD_JOBS):
        plan = RuntimeBuildPlan.from_json(
            read_bounded_record(entry / "plan.json", max_bytes=MAX_PLAN_BYTES)
        )
        scope = BuildScope(plan.source.checkout, prefix)
        _, job = read_runtime_build(scope, entry.name)
        owning_job = job.identifier == candidate.job.identifier
        if not owning_job and job.image_id == image:
            raise ValueError(f"Another build job records the image: {job.identifier}")
        if not owning_job and (
            job.state == "running" or conflicting_flock({entry / ".writer.lock": True})
        ):
            raise ValueError(f"Another build job may still be writing: {entry.name}")
        if candidate_tests_active(scope, entry.name):
            raise ValueError(f"Candidate-test writer is active: {entry.name}")
        if _exists(entry / CANDIDATE_TEST_JOURNAL):
            batch = read_candidate_tests(scope, entry.name)
            root = batch.review.data_root
            require_data_root(root, batch.review.data_root_identity)
            if _exists(root / CANDIDATE_TEST_EXECUTION_RECORD):
                raise ValueError(f"Unreconciled candidate-test execution: {entry.name}")
            if owning_job:
                owned_batch = batch
            elif batch.reconcile_required or any(
                attempt is not None and attempt.image_id == image
                for attempt in (batch.attempt, batch.review.attempt)
            ):
                raise ValueError(f"Candidate-test history may need the image: {entry.name}")
    return owned_batch


def _check_preparation_histories(prefix: Path, image: str) -> None:
    for entry in _jobs(prefix / PINNED_JOBS):
        if conflicting_flock({entry / ".writer.lock": True}):
            raise ValueError(f"Pinned runtime job writer is active: {entry.name}")
    for pinned in list_pinned_jobs(prefix):
        if pinned.state in {"running", "needs-recovery"}:
            raise ValueError(f"Pinned runtime job may still be writing: {pinned.identifier}")
        if image in (pinned.reviewed_id, pinned.image_id):
            raise ValueError(f"Pinned runtime job records the image: {pinned.identifier}")
    for entry in _jobs(prefix / "operations/preparation"):
        if conflicting_flock({prefix / "locks/operations" / f"{entry.name}.lock": True}):
            raise ValueError(f"Preparation job writer is active: {entry.name}")
        preparation = read_job(entry)
        if preparation.state in {"pending", "running", "needs-recovery"}:
            raise ValueError(f"Preparation job may still be writing: {entry.name}")
        if preparation.selection.image == image or any(
            stage.reused_image == image for stage in preparation.stages
        ):
            raise ValueError(f"Preparation job records the image: {entry.name}")


def _git(checkout: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(checkout), *args],
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout


def _require_registry(candidate: CandidateDisposal) -> None:
    registry = candidate.registry
    actual = _git(
        candidate.scope.checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    if (
        Path(actual.decode().strip()).resolve(strict=True) != registry
        or registry.resolve(strict=True) != registry
    ):
        raise ValueError("Cannot confirm the candidate's original Git registry")


def _check_registry(candidate: CandidateDisposal, retirement: TrialRetirement) -> None:
    _require_registry(candidate)
    checkout, registry = candidate.scope.checkout, candidate.registry
    for entry in _entries(registry):
        if entry.name.endswith("-trials") and set(_entries(entry)).difference(retirement.paths):
            raise ValueError(f"Keep the image: unattested trial records exist in {entry}")
    records = _git(checkout, "worktree", "list", "--porcelain", "-z").decode().split("\0\0")
    registered = set()
    primary = registry.parent if registry.name == ".git" else None
    for record in filter(None, records):
        header, *fields = record.split("\0")
        if not header.startswith("worktree "):
            raise ValueError("Unrecognized registered worktree")
        workspace = Path(header.removeprefix("worktree "))
        registered.add(workspace)
        if any(workspace == trial.attachment.candidate for trial in retirement.trials):
            continue
        trial_branch = any(
            field.startswith(tuple(f"branch refs/heads/{family}-" for family in FAMILIES))
            for field in fields
        )
        if (
            not workspace.is_absolute()
            or workspace.resolve(strict=True) != workspace
            or workspace not in (checkout, primary)
            or trial_branch
            or not all(
                field.startswith(("HEAD ", "branch ")) or field == "detached" for field in fields
            )
        ):
            raise ValueError(f"Keep the image: unattested registry worktree {workspace}")
        if _git(workspace, "status", "--porcelain", "--untracked-files=all", "-z"):
            raise ValueError(f"Keep the image: dirty registry worktree {workspace}")
    if checkout not in registered:
        raise ValueError("Candidate checkout is not registered as a worktree")


def _writer_guards(candidate: CandidateDisposal) -> tuple[Path, ...]:
    scope = candidate.scope
    return (
        scope.job_directory(candidate.job.identifier) / ".writer.lock",
        *(candidate.registry / f"{family}-upgrade.lock" for family in sorted(FAMILIES)),
        scope.prefix / ".install.lock",
    )


def _image_present(candidate: CandidateDisposal, docker: BoundDocker) -> bool:
    row = inspect_candidate_image(candidate.job, candidate.image, docker)
    if row is None:
        return False
    for field, reason in (("RepoTags", "tagged"), ("RepoDigests", "referenced by a digest")):
        values = row.get(field)
        if field not in row or (values is not None and not isinstance(values, list)):
            raise ValueError(f"Cannot confirm the candidate's Docker {field}")
        if values:
            raise ValueError(f"Keep the image: it is {reason}")
    return True


def _docker_rows(docker: BoundDocker, path: str) -> Iterator[dict[str, object]]:
    try:
        rows = json.loads(docker.require("GET", path, 200))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Unreadable Docker consumer inventory: {path}") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"Unrecognized Docker consumer inventory: {path}")
    yield from rows


def _check_mounts(mounts: object, image: str, container: str) -> None:
    if not isinstance(mounts, list) or not all(isinstance(mount, dict) for mount in mounts):
        raise ValueError(f"Cannot confirm Docker mount inventory: {container}")
    for mount in mounts:
        kind = mount.get("Type")
        if kind in ("bind", "volume", "tmpfs"):
            continue
        if kind != "image":
            raise ValueError(f"Cannot confirm Docker mount type: {container}")
        source = mount.get("Source")
        if isinstance(source, str) and re.fullmatch(r"[0-9a-f]{64}", source):
            source = f"sha256:{source}"
        try:
            source_id = immutable_image(source)
        except ValueError as error:
            # A tag may have moved since container creation; its current ID is not proof.
            raise ValueError(
                f"Cannot confirm exact Docker image mount source: {container}"
            ) from error
        if source_id == image:
            raise ValueError(
                f"A Docker image mount uses the candidate (including stopped): {container}"
            )


def _check_creation_intents(candidate: CandidateDisposal) -> None:
    for creation in serving_creations(candidate.scope.prefix):
        if creation.daemon == candidate.daemon:
            raise ValueError(f"Unresolved container creation or device probe: {creation.operation}")


def _check_docker_consumers(candidate: CandidateDisposal, docker: BoundDocker) -> None:
    _check_creation_intents(candidate)
    image = candidate.image
    for row in _docker_rows(docker, "/containers/json?all=true"):
        container_id = row.get("Id")
        if not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise ValueError("Cannot confirm immutable Docker container identities")
        primary = immutable_image(row.get("ImageID"))
        if primary == image:
            raise ValueError(
                f"A Docker container uses the image (including stopped): {container_id}"
            )
        inspection = docker_object(docker.require("GET", f"/containers/{container_id}/json", 200))
        if inspection.get("Id") != container_id or inspection.get("Image") != primary:
            raise ValueError(f"Docker container changed during inspection: {container_id}")
        _check_mounts(inspection.get("Mounts"), image, container_id)
        config = inspection.get("HostConfig")
        if not isinstance(config, dict):
            raise ValueError(f"Cannot confirm Docker mount inventory: {container_id}")
        if config.get("Mounts") is not None:
            _check_mounts(config["Mounts"], image, container_id)
    found = False
    for row in _docker_rows(docker, "/images/json?all=true"):
        identifier = immutable_image(row.get("Id"))
        parent = row.get("ParentId")
        if parent != "" and immutable_image(parent) == image:
            raise ValueError(f"A Docker child image references the candidate: {identifier}")
        found |= identifier == image
    if not found:
        raise ValueError("Cannot confirm the candidate in the Docker image inventory")


def review_candidate_disposal(scope: BuildScope, job: str, attempt: str) -> CandidateDisposal:
    candidate = _candidate(scope, job, attempt)
    guards = (trial_guard_path(scope.prefix), *_writer_guards(candidate))
    if conflicting_flock(dict.fromkeys(guards, True)) is not None:
        raise ValueError("A candidate build, trial, registry, or installation writer is active")
    batch = _check_build_histories(candidate)
    retirement = review_trials(scope, candidate.job, candidate.proof, batch)
    _check_registry(candidate, retirement)
    retirement.check_mounts(scope.prefix, candidate.engine, candidate.daemon)
    require_no_canonical_candidate_references(
        scope.prefix / "app", scope.prefix, (candidate.image,)
    )
    _check_selections(scope.prefix, candidate.image)
    _check_preparation_histories(candidate.scope.prefix, candidate.image)
    with approved_docker(candidate.engine, candidate.daemon) as docker:
        if not _image_present(candidate, docker):
            raise ValueError("The receipted candidate image is already absent")
        _check_docker_consumers(candidate, docker)
    return replace(
        candidate,
        proof=retirement.proof,
        trial_paths=retirement.paths,
        trial_bytes=retirement.size,
    )


def discard_candidate(
    scope: BuildScope,
    job: str,
    attempt: str,
    image: str,
    proof: str,
    *,
    deleting: bool,
    record_deleting: Callable[[], None],
) -> None:
    """Replay only the exact approved immutable image on its receipted daemon."""
    candidate = _candidate(scope, job, attempt)
    _require_registry(candidate)
    # Trial → build writer → registry family locks → installation. Test approval takes
    # its journal → shared trial → installation; disposal only observes journal writers.
    with trial_guard(scope.prefix, exclusive=True), ExitStack() as guards:
        for guard in _writer_guards(candidate):
            guards.enter_context(file_guard(guard, exclusive=True))
        if _candidate(scope, job, attempt) != candidate or candidate.image != image:
            raise ValueError("The approved candidate image or creation receipt changed")
        batch = _check_build_histories(candidate)
        retirement = review_trials(
            scope, candidate.job, candidate.proof, batch, guards=guards, replay=deleting
        )
        if retirement.proof != proof:
            raise ValueError("The approved candidate image or creation receipt changed")
        _check_registry(candidate, retirement)
        retirement.check_mounts(scope.prefix, candidate.engine, candidate.daemon)
        require_no_canonical_candidate_references(
            scope.prefix / "app", scope.prefix, (candidate.image,)
        )
        _check_selections(scope.prefix, candidate.image)
        _check_preparation_histories(scope.prefix, candidate.image)
        with approved_docker(candidate.engine, candidate.daemon) as docker:
            present = _image_present(candidate, docker)
            if not present:
                _check_creation_intents(candidate)
                if not deleting:
                    raise ValueError(
                        "The candidate disappeared before its approved deletion started"
                    )
            else:
                _check_docker_consumers(candidate, docker)
            if present and not _image_present(candidate, docker):
                raise ValueError("The candidate disappeared during Docker inspection")
            if not deleting:
                record_deleting()
                _check_docker_consumers(candidate, docker)
                if not _image_present(candidate, docker):
                    raise ValueError("The candidate disappeared before the Docker delete request")
            record_candidate_disposal(scope, candidate.job, image, proof)
            for trial in retirement.trials:
                retirement.check_mounts(scope.prefix, candidate.engine, candidate.daemon)
                trial.remove_worktree()
                trial.remove_record()
            if not present:
                return
            if retirement.trials:
                _check_docker_consumers(candidate, docker)
                if not _image_present(candidate, docker):
                    raise ValueError("The candidate disappeared during trial retirement")
            docker.require("DELETE", f"{image_path(image)}?force=false&noprune=true", 200)
            if _image_present(candidate, docker):
                raise ValueError("Docker did not remove the exact candidate image")
