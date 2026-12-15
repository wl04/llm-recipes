"""Conservative reconciliation of preparation execution, never of artifact ownership."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

from build_runtime import BUILD_INPUTS_LABEL, BUILD_TARGET_LABEL, temporary_build_tag
from docker_endpoint import DockerEngine
from lifecycle_locks import data_guard
from pinned_docker import (
    TAG_OCCUPIED,
    BoundDocker,
    SkippedPublication,
    approved_docker,
    docker_object,
    image_path,
)
from preparation_jobs import (
    JobRecord,
    ProcessIdentity,
    StageRecord,
    cancellation_requested,
    job_directory,
    open_job,
    read_job,
    read_staged_build_image_id,
    read_worker_result,
)
from preparation_jobs import (
    request_cancel as request_cancel,
)

UNRESOLVED = {"pending", "running", "needs-recovery"}
CONTAINER_PREFIX = "llm-recipes-prepare-"


def container_name(identifier: str, stage: str) -> str:
    return f"{CONTAINER_PREFIX}{identifier}-{stage}"


def _docker(*arguments: str, timeout: int = 15) -> str:
    result = subprocess.run(
        ["sudo", "-n", "docker", *arguments],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Cannot inspect preparation containers")
    return result.stdout.strip()


def confirm_container_stopped(recipe: str, name: str, *, stop: bool = False) -> None:
    """A name is a lookup key, never authority to stop a container by name."""
    operation = name.removeprefix(CONTAINER_PREFIX)
    if operation == name or not re.fullmatch(r"[a-f0-9]{32}-[\w.-]+", operation, re.ASCII):
        raise ValueError("Invalid managed preparation container name")
    identity = _preparation_identity(name, operation)
    if identity is None:
        return
    if _inspect_stopped(identity, recipe, operation):
        return
    if stop:
        _docker("container", "stop", "--time", "10", identity, timeout=20)
        observed = _preparation_identity(name, operation)
        if observed is None or (
            observed == identity and _inspect_stopped(identity, recipe, operation)
        ):
            return
    raise ValueError(f"Preparation container is not confirmed stopped: {name}")


def retire_preparation_container(
    recipe: str,
    *,
    operation: str,
    expected: str | None = None,
    docker: Callable[..., str] | None = None,
) -> None:
    """Remove a stopped direct writer so an outstanding attach cannot start it later."""
    name = CONTAINER_PREFIX + operation
    identity = _preparation_identity(name, operation, docker=docker)
    if identity is None:
        return
    if expected is not None and expected != identity:
        raise ValueError(f"Preparation container changed: {name}")
    if not _inspect_stopped(identity, recipe, operation, docker=docker):
        raise ValueError(f"Preparation container is not confirmed stopped: {name}")
    (docker or _docker)("container", "rm", identity)


def _preparation_identity(
    name: str, operation: str, *, docker: Callable[..., str] | None = None
) -> str | None:
    rows = (docker or _docker)(
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--format",
        '{{.ID}}\t{{.Names}}\t{{.Label "io.llm-recipes.operation"}}',
    )
    matches = set()
    for row in rows.splitlines():
        identity, _, rest = row.partition("\t")
        current_name, _, label = rest.partition("\t")
        if name in current_name.split(",") or label == operation:
            matches.add(identity)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Multiple containers match the preparation operation")
    (identity,) = matches
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("Unexpected preparation container identity")
    return identity


def _inspect_stopped(
    identity: str, recipe: str, operation: str, *, docker: Callable[..., str] | None = None
) -> bool:
    try:
        raw = json.loads((docker or _docker)("container", "inspect", identity))
        (container,) = raw
        labels = container["Config"]["Labels"]
        state = container["State"]
        owned = (
            container["Id"] == identity
            and labels["io.llm-recipes.recipe"] == recipe
            and labels["io.llm-recipes.operation"] == operation
        )
        status = state["Status"]
    except (KeyError, ValueError, TypeError) as error:
        raise ValueError("Incomplete preparation container evidence") from error
    if not owned:
        raise ValueError("Preparation container identity or labels do not match")
    return status in {"created", "exited", "dead"} and state.get("Running") is False


def _confirm_group_stopped(directory: Path, name: str, identity: ProcessIdentity) -> str | None:
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if boot != identity.boot_id:
        return None
    try:
        os.killpg(identity.pid, 0)
    except ProcessLookupError:
        pass
    else:
        raise ValueError("Preparation process group is active; wait or cancel the job")
    return _worker_evidence(directory, name)


def _worker_evidence(directory: Path, name: str) -> str:
    try:
        return read_worker_result(directory, name)
    except FileNotFoundError as error:
        raise ValueError(f"{name} waiter termination is unconfirmed") from error


def _confirm_docker_waiter(
    directory: Path,
    name: str,
    identity: ProcessIdentity | None,
    *,
    recorded_exit: int | None = None,
    image_observed: bool = False,
    skipped: SkippedPublication | None = None,
) -> bool:
    if identity is None:
        # The waiter cannot execute without a durable identity in this record.
        return False
    evidence = _confirm_group_stopped(directory, name, identity)
    if evidence is None:
        evidence = _worker_evidence(directory, name)
    if (
        evidence in {"not-started", "launch-failed"}
        and recorded_exit is None
        and not image_observed
    ):
        return False
    if evidence == "0" and recorded_exit in (None, 0):
        return True
    if evidence == str(TAG_OCCUPIED) and skipped is not None and not image_observed:
        skipped.verify(directory)
        return False
    raise ValueError(f"Docker {name} outcome is not confirmed by its waiter result")


def _confirm_attempt_image(
    docker: BoundDocker, reference: str, image_id: str, target: str, fingerprint: str
) -> None:
    metadata = docker_object(docker.require("GET", f"{image_path(reference)}/json", 200))
    config = metadata.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if (
        metadata.get("Id") != image_id
        or not isinstance(labels, dict)
        or labels.get(BUILD_TARGET_LABEL) != target
        or labels.get(BUILD_INPUTS_LABEL) != fingerprint
    ):
        raise ValueError(f"Image ID or managed build labels differ at {reference}")


def confirm_build_stopped(directory: Path, record: JobRecord, stage: StageRecord) -> None:
    """Confirm stopped execution without verifying artifacts or modifying Docker state."""
    pinned = record.pinned_build
    built = _confirm_docker_waiter(
        directory, "build", stage.process, recorded_exit=stage.returncode
    )
    if pinned is None:
        # Legacy builds saved a waiter result, but no endpoint or attempt image evidence.
        return
    published = _confirm_docker_waiter(
        directory,
        "publish",
        pinned.publish_worker,
        image_observed=pinned.published_image is not None,
        skipped=SkippedPublication(
            pinned.endpoint, pinned.daemon, pinned.built_image, record.selection.image
        )
        if pinned.built_image is not None
        else None,
    )
    # Saved image observations prove prior completion, not current readiness.
    need_build_observation = built and pinned.built_image is None
    need_publish_observation = published and pinned.published_image is None
    if not (need_build_observation or need_publish_observation):
        return

    action = "publish" if need_publish_observation else "build"
    try:
        engine = DockerEngine.from_endpoint(pinned.endpoint, interactive=False)
        if engine.endpoint != pinned.endpoint:
            raise ValueError("The recorded Docker socket path is redirected")
        with approved_docker(engine, pinned.daemon) as docker:
            if need_build_observation:
                _confirm_attempt_image(
                    docker,
                    temporary_build_tag(record.identifier),
                    read_staged_build_image_id(directory),
                    record.selection.image,
                    pinned.fingerprint,
                )
            if need_publish_observation:
                if pinned.built_image is None:
                    raise ValueError("Missing recorded publication source ID")
                _confirm_attempt_image(
                    docker,
                    record.selection.image,
                    pinned.built_image,
                    record.selection.image,
                    pinned.fingerprint,
                )
    except (OSError, ValueError) as error:
        raise ValueError(
            f"Docker {action} outcome is not confirmed on the recorded daemon: {error}"
        ) from error


def reconcile_job(
    prefix: Path,
    identifier: str,
    *,
    confirm_container: Callable[[str, str], None] | None = None,
) -> JobRecord:
    """Resolve interrupted execution; later preparation must plan and verify artifacts afresh."""
    directory = job_directory(prefix, identifier)
    models = Path(read_job(directory).selection.models)
    with data_guard(models, exclusive=True), open_job(prefix, identifier) as job:
        if Path(job.record.selection.models) != models:
            raise ValueError("Preparation data root changed during reconciliation")
        if job.record.state not in UNRESOLVED:
            return job.record
        stage = next(stage for stage in job.record.stages if not stage.verified)
        cancelled = cancellation_requested(job.directory)
        try:
            if stage.name == "build":
                confirm_build_stopped(job.directory, job.record, stage)
            elif stage.process is not None:
                _confirm_group_stopped(job.directory, stage.name, stage.process)
            if stage.container is not None:
                if stage.container != container_name(identifier, stage.name):
                    raise ValueError("Preparation container is not bound to this job and stage")
                recipe = job.record.selection.recipe
                if confirm_container is None:
                    confirm_container_stopped(recipe, stage.container, stop=cancelled)
                else:
                    confirm_container(recipe, stage.container)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            job.finish_interrupted(execution_stopped=False, cancelled=cancelled, detail=str(error))
            raise
        job.finish_interrupted(
            execution_stopped=True,
            cancelled=cancelled,
            detail="Cancellation confirmed" if cancelled else "Interrupted execution stopped",
        )
        return job.record


def iter_jobs(
    prefix: Path, *, on_unreadable: Callable[[], None] | None = None
) -> Iterator[tuple[Path, JobRecord]]:
    """Read preparation history; only explicit observers may skip unreadable entries."""
    directory = prefix / "operations/preparation"
    if directory.absolute() != directory.resolve():
        raise ValueError(f"Redirected preparation records: {directory}")
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        try:
            record = read_job(entry)
        except OSError, ValueError:
            if on_unreadable is None:
                raise
            on_unreadable()
        else:
            yield entry, record


def require_no_interrupted_jobs(
    prefix: Path, models: Path, *, except_removal: str | None = None
) -> None:
    from removal_journal import require_no_removal_operations
    from writer_intents import require_no_writer_intents

    require_no_removal_operations(prefix, except_operation=except_removal)
    require_no_writer_intents(models)
    for _, record in iter_jobs(prefix):
        if Path(record.selection.models) == models and record.state in UNRESOLVED:
            raise ValueError(f"Preparation job {record.identifier} requires reconciliation")
