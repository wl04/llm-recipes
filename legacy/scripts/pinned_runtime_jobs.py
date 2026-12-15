"""Prepare the reviewed tag of an installed runtime, without recipe selection or Git."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from build_runtime import (
    BuildPlan,
    ImageCapture,
    PinnedImageDecision,
    PublicationConflict,
    ResolvedRuntime,
    TrackedBuild,
    execute_build,
    image_missing_error,
    inspect_pinned_image,
    plan_build,
    resolve_runtime,
)
from docker_endpoint import DockerEngine, validate_saved_endpoint
from launcher import gpu_groups
from lifecycle_locks import build_guard, file_guard, image_publication_guard
from pinned_device import run_device_probe
from pinned_docker import (
    TAG_OCCUPIED,
    PinnedBuildDocker,
    PinnedDockerTarget,
    SkippedPublication,
    approved_docker,
    capture_docker_command,
    image_path,
)
from preparation_jobs import (
    ProcessIdentity,
    cancellation_requested,
    check_publication_result,
    read_worker_result,
    request_worker_cancel,
)
from preparation_runner import run_waited_command
from private_records import read_bounded_record, replace_private_record
from runtime_selection import runtime_identifier

JOB_DIRECTORY = Path("operations/pinned-runtime")
MAX_RECORD_BYTES = 16_384
MAX_DETAIL_CHARS = 512
HISTORY_CLEARED = ".history-cleared.json"
HISTORY_CLEARED_CONTENT = b'{"schema":1}\n'
RecordProcess = Callable[[ProcessIdentity], None]
Progress = Callable[[str], None]
JobState = Literal["running", "built", "reused", "failed", "cancelled", "needs-recovery", "stopped"]


class WaitedCommand(Protocol):
    def __call__(
        self,
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: RecordProcess,
        guards: tuple[int, ...],
        progress: Progress | None,
    ) -> tuple[int, int | None]: ...


@dataclass(frozen=True)
class InstallationStamp:
    digest: str
    commit: str | None
    dirty: bool | None

    def provenance(self) -> dict[str, object]:
        return {"source": "install", "commit": self.commit, "dirty": self.dirty}


@dataclass(frozen=True)
class PinnedRuntimeReview:
    prefix: Path
    runtime: ResolvedRuntime
    plan: BuildPlan
    installation: InstallationStamp
    engine: DockerEngine
    daemon: str
    decision: PinnedImageDecision


@dataclass(frozen=True)
class PinnedJob:
    identifier: str
    prefix: str
    locator: str
    tag: str
    fingerprint: str
    installation: str
    endpoint: str
    daemon: str
    created_at: str
    reviewed: Literal["missing", "available"]
    reviewed_id: str | None
    state: JobState = "running"
    detail: str = "Checking the approved installation and image"
    image_id: str | None = None
    build_worker: ProcessIdentity | None = None
    publish_worker: ProcessIdentity | None = None
    schema: int = 1
    publish_source: str | None = None

    def __post_init__(self) -> None:
        if type(self.schema) is not int or self.schema != 1:
            raise ValueError("Unsupported pinned runtime job version")
        _validate_identifier(self.identifier)
        runtime_identifier(self.locator)
        validate_saved_endpoint(self.endpoint)
        if (
            not Path(self.prefix).is_absolute()
            or not self.tag
            or not _digest(self.fingerprint)
            or not _digest(self.installation)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:-]{0,127}", self.daemon)
            or datetime.fromisoformat(self.created_at).utcoffset() is None
            or self.reviewed not in {"missing", "available"}
            or not _valid_result_id(self.reviewed_id, required=self.reviewed == "available")
            or self.state
            not in {
                "running",
                "built",
                "reused",
                "failed",
                "cancelled",
                "needs-recovery",
                "stopped",
            }
            or not _valid_result_id(self.image_id, required=self.state in {"built", "reused"})
            or not isinstance(self.detail, str)
            or (self.publish_worker is not None and self.build_worker is None)
            or (
                self.publish_source is not None
                and (
                    self.publish_worker is None
                    or not _valid_result_id(self.publish_source, required=True)
                )
            )
        ):
            raise ValueError("Invalid pinned runtime job record")

    @property
    def unresolved(self) -> bool:
        return self.state in {"running", "needs-recovery"}

    @property
    def stage(self) -> str:
        if self.publish_worker is not None:
            return "Tag publication"
        if self.build_worker is not None:
            return "Docker build"
        return "Image inspection"


def _valid_result_id(value: str | None, *, required: bool) -> bool:
    if not required:
        return value is None
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def _digest(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _installed_stamp(prefix: Path) -> InstallationStamp:
    contents = read_bounded_record(prefix / "app" / "VERSION", max_bytes=16_384)
    try:
        value = json.loads(contents)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid installed VERSION stamp") from error
    if not isinstance(value, dict) or not isinstance(value.get("installed_at"), str):
        raise ValueError("Invalid installed VERSION stamp")
    commit, dirty = value.get("repo_commit"), value.get("repo_dirty")
    if (commit is not None and not isinstance(commit, str)) or (
        dirty is not None and type(dirty) is not bool
    ):
        raise ValueError("Invalid installed source provenance")
    return InstallationStamp(hashlib.sha256(contents).hexdigest(), commit, dirty)


def _runtime_plan(prefix: Path, locator: str) -> tuple[ResolvedRuntime, BuildPlan]:
    runtime = resolve_runtime(prefix / "app", locator)
    plan = plan_build(runtime.source, runtime.pins)
    if plan.image != runtime.image:
        raise ValueError("The declared image changed; reload the runtime review")
    return runtime, plan


def _on_engine(
    engine: DockerEngine, capture: ImageCapture, command: list[str]
) -> subprocess.CompletedProcess[str]:
    if command[:2] != ["sudo", "docker"]:
        raise ValueError("Unexpected command for the reviewed Docker daemon")
    return capture(engine.argv(*command[2:]))


def preview_pinned_runtime(
    prefix: Path, locator: str, *, capture: ImageCapture = capture_docker_command
) -> PinnedRuntimeReview:
    """Read an exact installed build closure and inspect its declared tag without mutation."""
    prefix = prefix.expanduser().resolve()
    installation = _installed_stamp(prefix)
    runtime, plan = _runtime_plan(prefix, locator)
    engine = DockerEngine.current(interactive=False)
    daemon = engine.identity()
    decision = inspect_pinned_image(plan, capture=partial(_on_engine, engine, capture))
    return PinnedRuntimeReview(prefix, runtime, plan, installation, engine, daemon, decision)


def _validate_identifier(identifier: str) -> None:
    if not isinstance(identifier, str) or re.fullmatch(r"[0-9a-f]{32}", identifier) is None:
        raise ValueError("Invalid pinned runtime job ID")


def _directory(prefix: Path, identifier: str) -> Path:
    _validate_identifier(identifier)
    return prefix.expanduser().resolve() / JOB_DIRECTORY / identifier


def _open_directory(path: Path) -> int:
    if path.resolve() != path:
        raise ValueError(f"Redirected pinned runtime job directory: {path}")
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _create_directory(path: Path) -> None:
    for directory in (path.parent.parent, path.parent, path):
        if directory.resolve() != directory:
            raise ValueError(f"Redirected pinned runtime job directory: {directory}")
        directory.mkdir(mode=0o700, exist_ok=directory != path)
        parent = _open_directory(directory.parent)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def _serialize(job: PinnedJob) -> bytes:
    content = json.dumps(asdict(job)).encode()
    if len(content) > MAX_RECORD_BYTES:
        raise ValueError("Pinned runtime job record is too large")
    return content


def _save(directory: Path, job: PinnedJob) -> PinnedJob:
    content = _serialize(job)
    descriptor = _open_directory(directory)
    try:
        replace_private_record(descriptor, "record.json", content)
    finally:
        os.close(descriptor)
    return job


def read_pinned_job(prefix: Path, identifier: str) -> PinnedJob:
    """Read one versioned record within the exact installation prefix."""
    directory = _directory(prefix, identifier)
    contents = read_bounded_record(directory / "record.json", max_bytes=MAX_RECORD_BYTES)
    try:
        values = json.loads(contents)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid pinned runtime job record") from error
    if not isinstance(values, dict) or values.get("schema") != 1:
        raise ValueError("Unsupported pinned runtime job version")
    try:
        for key in ("build_worker", "publish_worker"):
            if values[key] is not None:
                values[key] = ProcessIdentity(**values[key])
        job = PinnedJob(**values)
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid pinned runtime job record") from error
    if job.identifier != identifier or job.prefix != str(directory.parents[2]):
        raise ValueError("Pinned runtime job is outside its recorded scope")
    return job


def history_cleared_marker(content: bytes) -> bool:
    return content in (b"", HISTORY_CLEARED_CONTENT)


def list_pinned_jobs(
    prefix: Path, *, on_unreadable: Callable[[], None] | None = None
) -> tuple[PinnedJob, ...]:
    """Read history independently of the installation, Docker, recipes, or Git."""
    root = prefix.expanduser().resolve() / JOB_DIRECTORY
    if root.resolve() != root:
        raise ValueError("Redirected pinned runtime job history")
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return ()
    records = []
    for entry in entries:
        try:
            try:
                records.append(read_pinned_job(prefix, entry.name))
            except FileNotFoundError as error:
                if entry.resolve(strict=True) != entry or not history_cleared_marker(
                    read_bounded_record(entry / HISTORY_CLEARED)
                ):
                    raise ValueError("Invalid pinned job history retirement receipt") from error
        except OSError, ValueError, RuntimeError:
            if on_unreadable is None:
                raise
            on_unreadable()
    return tuple(sorted(records, key=lambda job: (job.created_at, job.identifier), reverse=True))


def read_pinned_log(prefix: Path, identifier: str) -> str:
    """Read bounded plain tails for the selected job's Docker commands."""
    directory = _open_directory(_directory(prefix, identifier))
    try:
        tails = []
        for stage in ("build", "publish", "diagnostic"):
            try:
                descriptor = os.open(
                    f"{stage}.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
            except FileNotFoundError:
                continue
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Pinned runtime log is not a regular file")
                limit = 32_768
                chunk = os.pread(descriptor, limit, max(0, info.st_size - limit))
                tails.append(f"{stage}:\n{chunk.decode('utf-8', errors='replace')}")
            finally:
                os.close(descriptor)
        return "\n".join(tails)
    finally:
        os.close(directory)


def _confirm_waiters_stopped(directory: Path, job: PinnedJob) -> None:
    for name, worker in (("build", job.build_worker), ("publish", job.publish_worker)):
        if worker is None:
            # The waiter cannot execute until its identity is published in the job record.
            continue
        try:
            evidence = read_worker_result(directory, name)
        except FileNotFoundError as error:
            raise ValueError(f"Missing durable {name} waiter termination evidence") from error
        if name == "publish" and evidence == str(TAG_OCCUPIED) and job.publish_source is not None:
            SkippedPublication(job.endpoint, job.daemon, job.publish_source, job.tag).verify(
                directory
            )
            continue
        if evidence not in {"0", "not-started", "launch-failed"}:
            raise ValueError(
                f"Docker {name} outcome not confirmed by the waiter; job remains unresolved"
            )


def _check_daemon(review: PinnedRuntimeReview) -> None:
    PinnedDockerTarget(review.engine, review.daemon).verify_current()


def _check_scope(review: PinnedRuntimeReview) -> None:
    runtimes = review.prefix / "app" / "runtimes"
    if (
        review.plan.runtime != runtimes / review.runtime.family
        or review.plan.pins != runtimes / review.runtime.locator
        or review.plan.image != review.runtime.image
        or _installed_stamp(review.prefix) != review.installation
    ):
        raise ValueError("The installed snapshot changed; reload the runtime review")
    _check_daemon(review)


def prepare_pinned_runtime(
    review: PinnedRuntimeReview,
    *,
    wait: WaitedCommand = run_waited_command,
    capture: ImageCapture = capture_docker_command,
    progress: Progress | None = None,
    on_job: Callable[[PinnedJob], None] | None = None,
) -> PinnedJob:
    """Run one approved missing-only operation; a later attempt requires its own review."""
    decision = review.decision
    if decision.status != "missing" and decision.status != "available":
        raise ValueError(f"Cannot approve pinned preparation: {decision.detail}")
    job = PinnedJob(
        uuid4().hex,
        str(review.prefix),
        review.runtime.locator,
        review.plan.image,
        review.plan.fingerprint,
        review.installation.digest,
        review.engine.endpoint,
        review.daemon,
        datetime.now(UTC).isoformat(),
        decision.status,
        decision.image_id,
    )
    directory = _directory(review.prefix, job.identifier)
    _serialize(job)
    _create_directory(directory)
    with file_guard(directory / ".writer.lock", exclusive=True) as writer:
        _save(directory, job)
        if on_job is not None:
            on_job(job)

        def verify_installation() -> None:
            _check_scope(review)
            if cancellation_requested(directory):
                raise ValueError("Cancellation requested before image publication")

        docker = PinnedBuildDocker(PinnedDockerTarget(review.engine, review.daemon), capture)

        def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
            name, argv = docker.command(command, directory)

            def record(identity: ProcessIdentity) -> None:
                nonlocal job
                updated = (
                    replace(job, build_worker=identity, detail="Building the approved runtime")
                    if name == "build"
                    else replace(
                        job,
                        publish_worker=identity,
                        publish_source=command[-2],
                        detail="Publishing the reviewed tag",
                    )
                )
                job = _save(directory, updated)

            _, code = wait(
                directory,
                name,
                argv,
                record,
                (*pass_fds, writer),
                progress,
            )
            if code is None:
                raise ValueError(f"Pinned runtime {name} did not start")
            if name == "publish":
                check_publication_result(directory, docker.target, command, code)
            return code

        try:
            result = execute_build(
                review.plan,
                missing_only=True,
                prefix=review.prefix,
                revision=review.installation.provenance(),
                reviewed_image=decision,
                verify_installation=verify_installation,
                tracked=TrackedBuild(
                    directory,
                    docker.require_direct_access,
                    docker.target.verify_current,
                    docker.retire_temporary_image,
                ),
                run=run,
                capture=docker.capture,
            )
            _check_daemon(review)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            detail = str(error)
            for note in getattr(error, "__notes__", ()):
                detail += f"\n{note}"
            if len(detail) > MAX_DETAIL_CHARS:
                descriptor = _open_directory(directory)
                try:
                    replace_private_record(
                        descriptor, "diagnostic.log", detail.encode(errors="replace")
                    )
                finally:
                    os.close(descriptor)
                detail = detail[:MAX_DETAIL_CHARS] + "… See job log for details."
            if job.build_worker is not None and not isinstance(error, PublicationConflict):
                detail += "\nOpen Jobs to reconcile this attempt."
                return _save(directory, replace(job, state="needs-recovery", detail=detail))
            detail += "\nReload the runtime review before preparing again."
            state: JobState = "cancelled" if cancellation_requested(directory) else "failed"
            return _save(directory, replace(job, state=state, detail=detail))
        image_id = result.get("image_id")
        if not isinstance(image_id, str) or not _valid_result_id(image_id, required=True):
            raise ValueError("Build did not return a verified immutable image ID")
        reused = result.get("reused") is True
        detail = "Reused a verified image" if reused else "Built and published the reviewed tag"
        if cancellation_requested(directory):
            detail += "; cancellation arrived after completion"
        return _save(
            directory,
            replace(job, state="reused" if reused else "built", detail=detail, image_id=image_id),
        )


def cancel_pinned_job(prefix: Path, identifier: str) -> None:
    """Request a stop from this one-shot job's own waiter, not a recorded PID."""
    if read_pinned_job(prefix, identifier).unresolved:
        request_worker_cancel(_directory(prefix, identifier))


def _observe_job_tag(tag: str, capture: ImageCapture) -> str:
    result = capture(["sudo", "docker", "image", "inspect", "--format", "{{json .}}", tag])
    if result.returncode:
        detail = result.stderr.strip()
        if image_missing_error(tag, detail):
            return "missing"
        raise ValueError(f"Pinned tag inspection unavailable: {detail}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("Pinned tag inspection unavailable: invalid Docker response") from error
    image_id = value.get("Id") if isinstance(value, dict) else None
    if not _valid_result_id(image_id, required=True):
        raise ValueError("Pinned tag inspection unavailable: invalid image ID")
    return f"observed {image_id}"


def reconcile_pinned_job(
    prefix: Path, identifier: str, *, capture: ImageCapture = capture_docker_command
) -> PinnedJob:
    """Confirm ended client work without attributing observed Docker artifacts to this job."""
    prefix = prefix.expanduser().resolve()
    directory = _directory(prefix, identifier)
    job = read_pinned_job(prefix, identifier)
    if not job.unresolved:
        return job
    with (
        file_guard(directory / ".writer.lock", exclusive=True),
        build_guard(prefix, job.tag),
        image_publication_guard(job.tag),
    ):
        job = read_pinned_job(prefix, identifier)
        if not job.unresolved:
            return job
        _confirm_waiters_stopped(directory, job)
        engine = DockerEngine.from_endpoint(job.endpoint, interactive=False)
        if engine.endpoint != job.endpoint:
            raise ValueError("The recorded Docker socket path is redirected")
        if engine.identity() != job.daemon:
            raise ValueError("Cannot confirm the recorded Docker daemon")
        status = _observe_job_tag(job.tag, partial(_on_engine, engine, capture))
        if engine.identity() != job.daemon:
            raise ValueError("Cannot confirm the recorded Docker daemon")
        detail = (
            f"Owned Docker work ended; current tag: {status} (observation only). "
            "No successful build or reuse was recorded. No Docker artifacts were removed."
        )
        cancelled = cancellation_requested(directory)
        return _save(
            directory, replace(job, state="cancelled" if cancelled else "stopped", detail=detail)
        )


def check_pinned_device(
    review: PinnedRuntimeReview, *, capture: ImageCapture = capture_docker_command
) -> int:
    """Run the installed runtime's explicit, model-free check for a freshly inspected ID."""
    image_id = review.decision.image_id
    if review.decision.status != "available" or image_id is None:
        raise ValueError("Review a verified immutable image before checking the device")
    with build_guard(review.prefix, review.plan.image), image_publication_guard(review.plan.image):
        _check_scope(review)
        _, plan = _runtime_plan(review.prefix, review.runtime.locator)
        if plan != review.plan:
            raise ValueError("Runtime build inputs changed; reload the runtime review")
        inspect = partial(_on_engine, review.engine, capture)
        for reference in (plan.image, image_id):
            inspected = inspect_pinned_image(plan, reference=reference, capture=inspect)
            if (inspected.status, inspected.image_id) != ("available", image_id):
                raise ValueError(
                    f"Cannot verify the reviewed image at {reference}: {inspected.detail}"
                )
        with approved_docker(review.engine, review.daemon) as docker:

            def inspect_bound(command: list[str]) -> subprocess.CompletedProcess[str]:
                status, body = docker.request_result("GET", f"{image_path(command[-1])}/json")
                return subprocess.CompletedProcess(command, 0 if status == 200 else 1, body, body)

            for reference in (plan.image, image_id):
                inspected = inspect_pinned_image(plan, reference=reference, capture=inspect_bound)
                if (inspected.status, inspected.image_id) != ("available", image_id):
                    raise ValueError(
                        f"Cannot verify the reviewed image on the approved daemon: {reference}"
                    )
            _check_daemon(review)
            family = review.runtime.family
            code = run_device_probe(
                docker,
                review.engine,
                review.daemon,
                review.prefix,
                family=family,
                image_id=image_id,
                groups=[] if family == "radiance" else gpu_groups(),
                user=f"{os.getuid()}:{os.getgid()}",
            )
        _check_daemon(review)
        return code
