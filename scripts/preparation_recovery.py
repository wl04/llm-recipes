"""Conservative reconciliation of preparation execution, never of artifact ownership."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

from lifecycle_locks import data_guard
from preparation_jobs import (
    JobRecord,
    ProcessIdentity,
    cancellation_requested,
    job_directory,
    open_job,
    read_job,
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


def _confirm_group_stopped(directory: Path, name: str, identity: ProcessIdentity) -> None:
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if boot != identity.boot_id:
        return
    try:
        os.killpg(identity.pid, 0)
    except ProcessLookupError:
        pass
    else:
        raise ValueError("Preparation process group is active; wait or cancel the job")
    try:
        read_worker_result(directory, name)
    except FileNotFoundError as error:
        raise ValueError("Worker termination is unconfirmed on this boot") from error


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
            if stage.process is not None:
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


def iter_jobs(prefix: Path) -> Iterator[tuple[Path, JobRecord]]:
    directory = prefix / "operations/preparation"
    if directory.absolute() != directory.resolve():
        raise ValueError(f"Redirected preparation records: {directory}")
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        yield entry, read_job(entry)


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
