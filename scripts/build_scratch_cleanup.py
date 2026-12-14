"""Review and recover deletion of a receipted Docker build context, not its job."""

import hashlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from build_scratch import SCRATCH_CLEANUP, ContextEntry, read_context_receipt, verify_context
from docker_bindings import inspect_recorded_bindings
from docker_endpoint import DockerEngine
from lifecycle_locks import file_guard, trial_guard
from private_records import read_bounded_record, replace_private_record
from removal_entries import (
    EntryIdentity,
    RemovalEntry,
    RemovalState,
    has_safe_directory_permissions,
    remove_entry,
)
from removal_mounts import require_unmounted_paths
from runtime_build_jobs import BuildJob, BuildScope, read_runtime_build


@dataclass(frozen=True)
class ScratchCleanupReview:
    scope: BuildScope
    job: BuildJob
    context: tuple[ContextEntry, ...]
    entry: RemovalEntry
    resuming: bool

    @property
    def bytes(self) -> int:
        return sum(item.size for item in self.context)


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _intent(review: ScratchCleanupReview, state: RemovalState) -> dict[str, object]:
    encoded_context = json.dumps([asdict(entry) for entry in review.context], sort_keys=True)
    return {
        "schema": 1,
        "job": review.job.identifier,
        "attempt": review.job.attempt,
        "plan": review.job.plan_sha256,
        "checkout": str(review.scope.checkout),
        "prefix": str(review.scope.prefix),
        "ownership": hashlib.sha256(encoded_context.encode()).hexdigest(),
        "parent": asdict(review.entry.parent),
        "state": state,
    }


def scratch_cleanup_identity(review: ScratchCleanupReview) -> str:
    """Identify the approved scope independently of its deletion progress."""
    return hashlib.sha256(
        json.dumps(_intent(review, "pending"), sort_keys=True).encode()
    ).hexdigest()


def _saved_review(review: ScratchCleanupReview) -> ScratchCleanupReview:
    path = review.entry.path.parent / SCRATCH_CLEANUP
    try:
        content = read_bounded_record(path)
    except FileNotFoundError:
        return review
    try:
        value = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError("Unreadable build scratch cleanup record") from error
    if not isinstance(value, dict) or type(value.get("schema")) is not int:
        raise ValueError("Unsupported build scratch cleanup record")
    state = value.get("state")
    if state not in ("pending", "detached", "completed") or value != _intent(review, state):
        raise ValueError("Build scratch cleanup scope changed")
    return replace(review, entry=replace(review.entry, state=state), resuming=True)


def _require_reviewed_context(review: ScratchCleanupReview) -> None:
    entry = review.entry
    source_present = _present(entry.path)
    detached_present = _present(entry.quarantine)
    if entry.state == "completed":
        if source_present or detached_present:
            raise ValueError("Build scratch reappeared after cleanup")
    elif source_present and not detached_present and entry.state == "pending":
        verify_context(entry.path, review.context)
    elif detached_present and not source_present and review.resuming:
        verify_context(
            entry.quarantine, review.context, partially_removed=entry.state == "detached"
        )
    elif source_present or detached_present or entry.state != "detached" or not review.resuming:
        raise ValueError("Build scratch or its cleanup quarantine changed")


def review_scratch_cleanup(
    scope: BuildScope,
    identifier: str,
    *,
    include_completed: bool = False,
    retired_attempt: str | None = None,
) -> ScratchCleanupReview:
    """Read the exact owned context. Leave old or unfinished attempts protected."""
    _, job = read_runtime_build(scope, identifier)
    if retired_attempt is not None:
        if retired_attempt == job.attempt:
            raise ValueError("The expected retired build attempt is still current")
        job = replace(job, attempt=retired_attempt)
    elif job.attempt is None or job.state not in {"succeeded", "failed", "cancelled"}:
        raise ValueError("Only a finished build attempt can be reviewed for scratch cleanup")
    attempt = job.attempt_directory(scope)
    if attempt.resolve(strict=True) != attempt:
        raise ValueError("Redirected build attempt")
    try:
        context = read_context_receipt(attempt)
    except FileNotFoundError as error:
        raise ValueError("No recorded ownership for this build context") from error
    root = next(item for item in context if item.relative == ".")
    parent = attempt.lstat()
    if not has_safe_directory_permissions(parent) or any(
        item.is_directory and item.mode & (stat.S_IWGRP | stat.S_IWOTH) for item in context
    ):
        raise ValueError("Build scratch directories permit group or other writes")
    entry = RemovalEntry(
        attempt / "container",
        attempt / f".lifecycle-remove-{job.attempt}-0",
        EntryIdentity.observe(parent),
        EntryIdentity(root.device, root.inode, stat.S_IFDIR),
    )
    review = _saved_review(ScratchCleanupReview(scope, job, context, entry, False))
    _require_reviewed_context(review)
    if review.entry.state == "completed" and not include_completed:
        raise ValueError("Build scratch is already removed")
    return review


def _check_mounts(paths: tuple[Path, Path], prefix: Path) -> None:
    require_unmounted_paths(paths)
    engine = DockerEngine.current(interactive=False)
    if bindings := inspect_recorded_bindings((paths[0].parent,), prefix=prefix, current=engine):
        raise ValueError(f"A container still mounts build scratch: {bindings[0].source}")
    require_unmounted_paths(paths)


def _save(review: ScratchCleanupReview, entry: RemovalEntry) -> None:
    attempt = entry.path.parent
    if attempt != attempt.resolve(strict=True):
        raise ValueError("Redirected build scratch parent")
    descriptor = os.open(attempt, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if EntryIdentity.observe(os.fstat(descriptor)) != entry.parent:
            raise ValueError("Build scratch cleanup parent changed")
        content = json.dumps(_intent(review, entry.state), sort_keys=True).encode()
        replace_private_record(descriptor, SCRATCH_CLEANUP, content)
    finally:
        os.close(descriptor)


def _matches_owned_entry(path: Path, identity: EntryIdentity, expected: ContextEntry) -> bool:
    if identity != EntryIdentity(expected.device, expected.inode, stat.S_IFMT(expected.mode)):
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        EntryIdentity.observe(info) == identity
        and info.st_mode == expected.mode
        and (
            expected.is_directory
            or (info.st_nlink, info.st_size, info.st_ctime_ns)
            == (1, expected.size, expected.updated_ns)
        )
    )


def apply_scratch_cleanup(
    approved: ScratchCleanupReview,
    *,
    check_mounts: Callable[[tuple[Path, Path], Path], None] = _check_mounts,
) -> None:
    """Clean only the reviewed copy; require exclusion of unmanaged writers and mounts."""
    scope = approved.scope
    directory = scope.job_directory(approved.job.identifier)
    read_runtime_build(scope, approved.job.identifier)
    with (
        trial_guard(scope.prefix, exclusive=True),
        file_guard(directory / ".writer.lock", exclusive=True),
        file_guard(scope.prefix / ".install.lock", exclusive=True),
    ):
        if review_scratch_cleanup(scope, approved.job.identifier) != approved:
            raise ValueError("Build scratch cleanup scope changed; review it again")
        paths = (approved.entry.path, approved.entry.quarantine)
        check_mounts(paths, scope.prefix)
        if review_scratch_cleanup(scope, approved.job.identifier) != approved:
            raise ValueError("Build scratch cleanup scope changed; review it again")
        _save(approved, approved.entry)
        receipt = {approved.entry.quarantine / item.relative: item for item in approved.context}

        def check_child(path: Path, identity: EntryIdentity) -> None:
            expected = receipt.get(path)
            if expected is None or not _matches_owned_entry(path, identity, expected):
                raise ValueError(f"Unreviewed build scratch entry: {path}")

        remove_entry(
            approved.entry, record=lambda updated: _save(approved, updated), check_child=check_child
        )
