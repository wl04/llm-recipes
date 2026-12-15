"""Scoped standalone build jobs; only inspected, untagged image IDs are published."""

import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from build_runtime import build_command, write_build_context
from build_scratch import (
    ContextOwnershipLimit,
    record_build_context,
    require_finished_scratch_cleanup,
)
from candidate_creation import (
    CREATION_RECEIPT,
    PROOF_ERRORS,
    CandidateBuilder,
    candidate_builder,
)
from lifecycle_locks import build_guard, file_guard
from paths import runtime_prefix
from pinned_docker import docker_object, image_path
from preparation_jobs import (
    ProcessIdentity,
    cancellation_requested,
    read_worker_result,
    request_worker_cancel,
)
from preparation_runner import run_waited_command
from private_records import read_private_record, replace_private_record
from runtime_build_plan import (
    MAX_PLAN_BYTES,
    RuntimeBuildPlan,
    TrialInstallation,
    bind_trial_installation,
    validate_runtime_build,
)

JOB_DIRECTORY = Path("operations/runtime-build")
JOB_STATES = {"approved", "running", "succeeded", "failed", "cancelled"}
LABEL_NAMESPACE = "io.llm-recipes.runtime-build"


def runtime_build_prefix(application: Path, requested: Path | None = None) -> Path:
    """Resolve the job prefix for a source checkout or the active installed launcher."""
    installed = not (application / ".git").exists()
    prefix = requested or (application.parent if installed else runtime_prefix())
    prefix = prefix.expanduser().resolve()
    if installed and application != prefix / "app":
        raise ValueError(f"Runtime builds require the installed launcher at {prefix / 'app'}")
    return prefix


@dataclass(frozen=True)
class BuildScope:
    checkout: Path
    prefix: Path

    def __post_init__(self) -> None:
        if any(path.resolve() != path for path in (self.checkout, self.prefix)):
            raise ValueError("Runtime build scope paths must be canonical")

    def job_directory(self, identifier: str) -> Path:
        _require_id(identifier)
        return self.prefix / JOB_DIRECTORY / identifier


def _require_id(identifier: str) -> None:
    if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
        raise ValueError("Invalid runtime build job or attempt ID")


def _is_image_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class BuildJob:
    identifier: str
    plan_sha256: str
    state: str = "approved"
    attempt: str | None = None
    image_id: str | None = None
    returncode: int | None = None
    schema: int = 1
    created_at: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.identifier)
        if self.created_at is not None and (
            not isinstance(self.created_at, str)
            or datetime.fromisoformat(self.created_at).utcoffset() is None
        ):
            raise ValueError("Invalid runtime build creation time")
        if (
            type(self.schema) is not int
            or self.schema != 1
            or self.state not in JOB_STATES
            or not re.fullmatch(r"[0-9a-f]{64}", self.plan_sha256)
        ):
            raise ValueError("Invalid runtime build job record")
        if self.attempt is not None:
            _require_id(self.attempt)
        if (
            (self.state == "approved") != (self.attempt is None)
            or (self.state == "succeeded") != _is_image_id(self.image_id)
            or (self.image_id is not None and not _is_image_id(self.image_id))
            or (self.returncode is not None and type(self.returncode) is not int)
            or (self.state in {"approved", "running"} and self.returncode is not None)
            or (self.state == "succeeded" and self.returncode != 0)
        ):
            raise ValueError("Inconsistent runtime build job result")

    def attempt_directory(self, scope: BuildScope) -> Path:
        if self.attempt is None:
            raise ValueError("Runtime build has no attempt")
        return scope.job_directory(self.identifier) / self.attempt


class WaitedBuild(Protocol):
    def __call__(
        self,
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int | None]: ...


DockerCapture = Callable[[list[str]], subprocess.CompletedProcess[str]]


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    if path.resolve() != path:
        raise ValueError(f"Redirected runtime build directory: {path}")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _mkdir(path: Path, *, exist_ok: bool = True) -> None:
    if path.resolve() != path:
        raise ValueError(f"Redirected runtime build directory: {path}")
    if not path.parent.is_dir():
        _mkdir(path.parent)
    path.mkdir(mode=0o700, exist_ok=exist_ok)
    with _directory(path.parent) as parent:
        os.fsync(parent)


def _read(directory: Path, name: str, limit: int = 4096) -> bytes:
    with _directory(directory) as descriptor:
        return read_private_record(descriptor, name, max_bytes=limit)


def _write(directory: Path, name: str, contents: bytes) -> None:
    with _directory(directory) as descriptor:
        replace_private_record(descriptor, name, contents)


def _save_job(directory: Path, job: BuildJob) -> BuildJob:
    _write(directory, "record.json", json.dumps(asdict(job), indent=2).encode() + b"\n")
    return job


class _ForeignBuildApproval(ValueError):
    pass


def read_runtime_build(scope: BuildScope, identifier: str) -> tuple[RuntimeBuildPlan, BuildJob]:
    """Read approval and recorded provenance without authorizing any further operation."""
    directory = scope.job_directory(identifier)
    try:
        plan = RuntimeBuildPlan.from_json(_read(directory, "plan.json", MAX_PLAN_BYTES))
        if plan.prefix != scope.prefix or plan.source.checkout != scope.checkout:
            raise _ForeignBuildApproval("Runtime build job does not match its approved scope")
        record = json.loads(_read(directory, "record.json"))
        if not isinstance(record, dict):
            raise ValueError("Invalid runtime build job record")
        job = BuildJob(**record)
    except FileNotFoundError as error:
        raise ValueError(f"No runtime build job {identifier} in {scope.prefix}") from error
    except TypeError as error:
        raise ValueError("Invalid runtime build job record") from error
    if job.identifier != identifier or job.plan_sha256 != plan.fingerprint:
        raise ValueError("Runtime build job does not match its approved scope")
    return plan, job


def list_runtime_builds(
    scope: BuildScope, *, on_unreadable: Callable[[], None] | None = None
) -> Iterator[tuple[str, BuildJob]]:
    """List readable approvals bound to this checkout and prefix without resuming them."""
    try:
        with _directory(scope.prefix / JOB_DIRECTORY) as descriptor:
            identifiers = sorted(os.listdir(descriptor))
    except FileNotFoundError:
        return
    for identifier in identifiers:
        try:
            plan, job = read_runtime_build(scope, identifier)
        except _ForeignBuildApproval:
            continue
        except OSError, ValueError:
            if on_unreadable is not None:
                on_unreadable()
            continue
        yield f"{plan.family}/{plan.release}", job


def runtime_build_log_tail(scope: BuildScope, job: BuildJob) -> str:
    """Read the end of the log for a scoped job observation."""
    if job.attempt is None:
        return ""
    try:
        with _directory(job.attempt_directory(scope)) as directory:
            descriptor = os.open(
                "build.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Runtime build log is not a regular file")
                return os.pread(descriptor, 8192, max(0, info.st_size - 8192)).decode(
                    "utf-8", "replace"
                )
            finally:
                os.close(descriptor)
    except FileNotFoundError:
        return ""


def approve_runtime_build(plan: RuntimeBuildPlan) -> BuildJob:
    """Persist an explicitly approved preview without touching Docker or upstream."""
    scope = BuildScope(plan.source.checkout, plan.prefix)
    contents = plan.to_json()
    if len(contents) > MAX_PLAN_BYTES:
        raise ValueError("Runtime build preview is too large")
    with build_guard(plan.prefix, plan.image):
        validate_runtime_build(plan)
        job = BuildJob(uuid4().hex, plan.fingerprint, created_at=datetime.now(UTC).isoformat())
        directory = scope.job_directory(job.identifier)
        _mkdir(directory, exist_ok=False)
        _write(directory, "plan.json", contents)
        return _save_job(directory, job)


def runtime_build_status(scope: BuildScope, identifier: str) -> BuildJob:
    """Return recorded build progress, without joining a lease or contacting Docker."""
    return read_runtime_build(scope, identifier)[1]


def cancel_runtime_build(
    scope: BuildScope, identifier: str, *, expected_attempt: str | None = None
) -> None:
    """Request cancellation from this attempt's own waiter; never signal recorded PIDs."""
    _, job = read_runtime_build(scope, identifier)
    if expected_attempt is not None and job.attempt != expected_attempt:
        raise ValueError("Runtime build attempt changed; refresh before requesting cancellation")
    if job.state != "running":
        raise ValueError("Runtime build has no running or interrupted attempt to cancel")
    request_worker_cancel(job.attempt_directory(scope))


def _labels(job: BuildJob) -> dict[str, str]:
    return {
        f"{LABEL_NAMESPACE}.job": job.identifier,
        f"{LABEL_NAMESPACE}.attempt": str(job.attempt),
        f"{LABEL_NAMESPACE}.plan": job.plan_sha256,
    }


def _docker_capture(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=30)


def _inspect_result(image_id: str, job: BuildJob, capture: DockerCapture) -> None:
    result = capture(["sudo", "-n", "docker", "image", "inspect", image_id])
    result.check_returncode()
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("Unreadable Docker image inspection response") from error
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(row := rows[0], dict):
        raise ValueError("Unexpected Docker image inspection response")
    validate_runtime_build_image(job, image_id, row)


def validate_runtime_build_image(job: BuildJob, image_id: str, row: dict[str, object]) -> None:
    """Reject image inspection evidence that does not match the immutable attempt."""
    config = row.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if (
        row.get("Id") != image_id
        or not isinstance(labels, dict)
        or any(labels.get(name) != value for name, value in _labels(job).items())
    ):
        raise ValueError("Build result does not belong to the approved attempt")


def read_successful_runtime_build(
    scope: BuildScope, identifier: str
) -> tuple[RuntimeBuildPlan, BuildJob]:
    """Read a persisted success without checking whether its image is still available."""
    plan, job = read_runtime_build(scope, identifier)
    if job.state != "succeeded" or job.image_id is None:
        raise ValueError("Runtime build has no successful immutable result")
    return plan, job


def inspect_runtime_build_result(
    scope: BuildScope,
    identifier: str,
    *,
    capture: DockerCapture = _docker_capture,
    for_trial: bool = False,
    verification: TrialInstallation | None = None,
) -> tuple[RuntimeBuildPlan, BuildJob]:
    """Read and verify a completed build against local inputs and its current Docker image.

    This observation does not authorize attachment or select the image for any recipe.
    """
    plan, job = read_successful_runtime_build(scope, identifier)
    if for_trial and verification is None:
        plan = bind_trial_installation(plan)
    validate_runtime_build(plan, verification=verification)
    assert job.image_id is not None
    _inspect_result(job.image_id, job, capture)
    return plan, job


def _finish_attempt(
    scope: BuildScope,
    plan: RuntimeBuildPlan,
    job: BuildJob,
    capture: DockerCapture,
    builder: CandidateBuilder | None = None,
) -> BuildJob:
    attempt = job.attempt_directory(scope)
    try:
        evidence = read_worker_result(attempt, "build")
    except FileNotFoundError as error:
        try:
            _read(attempt, "worker.json")
        except FileNotFoundError:
            # A waiter cannot start Docker until the frontend durably publishes its identity.
            evidence = "not-started"
        else:
            raise ValueError(
                "Missing durable Docker client exit; build remains unreconciled"
            ) from error
    returncode = None if evidence in {"not-started", "launch-failed"} else int(evidence)
    image_id = None
    if cancellation_requested(attempt):
        state = "cancelled"
    elif returncode != 0:
        state = "failed"
    else:
        validate_runtime_build(plan)
        image_id = _read(attempt, "image-id", 128).decode("ascii").strip()
        if not _is_image_id(image_id):
            raise ValueError("Docker build did not record a valid immutable image ID")
        attested = False
        if builder is not None:
            try:
                row = docker_object(
                    builder.connection.require("GET", f"{image_path(image_id)}/json", 200)
                )
                validate_runtime_build_image(job, image_id, row)
                attested = True
                _write(
                    attempt,
                    CREATION_RECEIPT,
                    json.dumps(
                        {
                            "schema": 1,
                            "job": job.identifier,
                            "attempt": job.attempt,
                            "plan": job.plan_sha256,
                            "image": image_id,
                            "endpoint": builder.engine.endpoint,
                            "daemon": builder.daemon,
                        },
                        sort_keys=True,
                    ).encode(),
                )
            except PROOF_ERRORS:
                # Inspection or receipt persistence is not a prerequisite to a legacy success.
                pass
        if not attested:
            _inspect_result(image_id, job, capture)
        state = "succeeded"
    return _save_job(
        scope.job_directory(job.identifier),
        replace(
            job,
            state=state,
            image_id=image_id,
            returncode=returncode,
        ),
    )


def reconcile_runtime_build(
    scope: BuildScope,
    identifier: str,
    *,
    capture: DockerCapture = _docker_capture,
    expected_attempt: str | None = None,
) -> BuildJob:
    """Finalize an interrupted attempt only after its leased execution has ended."""
    directory = scope.job_directory(identifier)
    read_runtime_build(scope, identifier)
    with file_guard(directory / ".writer.lock", exclusive=True):
        plan, job = read_runtime_build(scope, identifier)
        if expected_attempt is not None and job.attempt != expected_attempt:
            raise ValueError("Runtime build attempt changed; reopen the job before reconciling")
        if job.state != "running":
            return job
        with build_guard(plan.prefix, plan.image):
            return _finish_attempt(scope, plan, job, capture)


def run_runtime_build(
    scope: BuildScope,
    identifier: str,
    *,
    expected_job: BuildJob | None = None,
    run: WaitedBuild = run_waited_command,
    capture: DockerCapture = _docker_capture,
    progress: Callable[[str], None] | None = None,
) -> BuildJob:
    """Run or retry the same approved bytes, never resolving upstream or publishing a tag."""
    directory = scope.job_directory(identifier)
    read_runtime_build(scope, identifier)
    with file_guard(directory / ".writer.lock", exclusive=True) as writer:
        plan, job = read_runtime_build(scope, identifier)
        if expected_job is not None and job != expected_job:
            raise ValueError("Runtime build attempt changed; reopen the job before retrying")
        if job.state not in {"approved", "failed", "cancelled"}:
            raise ValueError(
                f"Cannot retry a {job.state} runtime build; reconcile interrupted work first"
            )
        if job.attempt is not None:
            require_finished_scratch_cleanup(job.attempt_directory(scope))
        with build_guard(plan.prefix, plan.image) as guards:
            validate_runtime_build(plan)
            attempt_id = uuid4().hex
            job = replace(job, state="running", attempt=attempt_id, returncode=None)
            attempt = job.attempt_directory(scope)
            _mkdir(attempt, exist_ok=False)
            context = attempt / "container"
            write_build_context(plan.inputs, context)
            try:
                record_build_context(attempt, plan.inputs)
            except ContextOwnershipLimit as error:
                if progress is not None:
                    progress(f"Build scratch will be retained: {error}\n")
            command = build_command(
                context,
                plan.base_image,
                None,
                plan.max_jobs,
                attempt_id=attempt_id,
                platform="linux/amd64",
                iidfile=attempt / "image-id",
                labels=_labels(job),
            )
            _save_job(directory, job)

            def record_process(identity: ProcessIdentity) -> None:
                _write(attempt, "worker.json", json.dumps(asdict(identity)).encode())

            with candidate_builder(
                enabled=capture is _docker_capture,
                attempt_label=f"{LABEL_NAMESPACE}.attempt={attempt_id}",
            ) as builder:
                descriptor = builder.socket_fd if builder is not None else None
                inherited = (
                    (*guards, writer) if descriptor is None else (*guards, writer, descriptor)
                )
                argv = tuple(command) if builder is None else builder.command(command)
                run(attempt, "build", argv, record_process, inherited, progress)
                return _finish_attempt(scope, plan, job, capture, builder)
