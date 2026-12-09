"""Durable, ordered deletion progress for an already approved and preserved scope."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast
from uuid import uuid4

from atomic_rename import rename_without_replacement
from lifecycle_locks import file_guard
from private_records import read_private_record, replace_private_record
from removal_entries import EntryIdentity, RemovalEntry, RemovalState, remove_entry

_RECORD = "deletion.json"
_MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class DeletionProgress:
    operation: str
    models: Path
    entries: tuple[RemovalEntry, ...]

    def __post_init__(self) -> None:
        _operation_id(self.operation)
        if not self.models.is_absolute() or ".." in self.models.parts or not self.entries:
            raise ValueError("Invalid deletion scope")
        paths = {entry.path for entry in self.entries}
        if len(paths) != len(self.entries) or any(
            paths.intersection(path.parents) or self.models.is_relative_to(path) for path in paths
        ):
            raise ValueError("Overlapping deletion entries")
        previous = 0
        detached = False
        for index, entry in enumerate(self.entries):
            if entry.quarantine.name != f".lifecycle-remove-{self.operation}-{index}":
                raise ValueError(f"Unexpected removal quarantine: {entry.quarantine}")
            order = {"completed": 0, "detached": 1, "pending": 2}[entry.state]
            if order < previous or (entry.state == "detached" and detached):
                raise ValueError("Invalid deletion progress")
            previous = order
            detached |= entry.state == "detached"


class DeletionJournal:
    """A writer borrowed from a journal context, not deletion authorization."""

    def __init__(self, directory: Path, descriptor: int, progress: DeletionProgress) -> None:
        self._directory = directory
        self._fd = descriptor
        self._progress: DeletionProgress | None = progress

    def remove_entries(self) -> None:
        """Apply or resume recorded entries after the caller rechecks scope under guards."""
        progress = self._progress
        if progress is None:
            raise ValueError("Reopen the deletion journal before retrying")
        self._progress = None
        for index in range(len(progress.entries)):
            progress = self._remove_one(progress, index)
        self._progress = progress

    def retire(self, *, verify: Callable[[], None]) -> None:
        """Verify the final scope and durably remove the completed journal."""
        progress = self._progress
        if progress is None:
            raise ValueError("Reopen the deletion journal before retrying")
        _require_completed(progress)
        self._progress = None
        self._check_progress(progress)
        _verify_deleted_entries(progress)
        verify()
        _verify_deleted_entries(progress)
        marker = _retirement_marker(self._directory)
        with _pinned_directory(self._directory.parent) as parent:
            _check_named_directory(self._directory.parent, parent)
            self._check_progress(progress)
            if _directory_entries(self._directory, self._fd) != {_RECORD}:
                raise ValueError(f"Unexpected deletion journal entries: {self._directory}")
            rename_without_replacement(parent, self._directory.name, marker.name)
            _check_named_directory(marker, self._fd)
            _check_named_directory(marker.parent, parent)
            _purge_retired_directory(marker, self._fd, parent, progress.operation)

    def _remove_one(self, progress: DeletionProgress, index: int) -> DeletionProgress:
        self._check_progress(progress)

        def record(updated: RemovalEntry) -> None:
            nonlocal progress
            entries = (*progress.entries[:index], updated, *progress.entries[index + 1 :])
            next_progress = replace(progress, entries=entries)
            self._check_progress(progress)
            _write_progress(self._fd, next_progress)
            self._check_progress(next_progress)
            progress = next_progress

        remove_entry(progress.entries[index], record=record)
        return progress

    def _check_progress(self, progress: DeletionProgress) -> None:
        _check_named_directory(self._directory, self._fd)
        if _read_progress(self._fd, progress.operation) != progress:
            raise ValueError("Deletion journal changed on disk")

    def close(self) -> None:
        self._progress = None


def require_no_removal_operations(prefix: Path) -> None:
    """Block writers while any published journal awaits final verification or recovery."""
    directory = _journal_root(prefix)
    if directory != directory.resolve():
        raise ValueError(f"Redirected deletion journal directory: {directory}")
    try:
        observed = directory.lstat()
    except FileNotFoundError:
        return
    with _pinned_directory(directory) as descriptor:
        if not os.path.samestat(observed, os.fstat(descriptor)):
            raise ValueError(f"Deletion journal directory changed: {directory}")
        try:
            for name in sorted(os.listdir(descriptor)):
                operation = name.removeprefix(".retired-")
                if re.fullmatch(r"[0-9a-f]{32}", operation):
                    raise ValueError(f"Removal operation {operation} requires reconciliation")
                if _unpublished_directory(descriptor, name):
                    continue
                raise ValueError(f"Unrecognized removal journal entry: {directory / name}")
        except OSError as error:
            raise ValueError(f"Cannot inspect removal journals: {directory}: {error}") from error
        _check_named_directory(directory, descriptor)


def _unpublished_directory(descriptor: int, name: str) -> bool:
    if not re.fullmatch(r"\.new-[0-9a-f]{32}", name):
        return False
    try:
        info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
    except OSError as error:
        raise ValueError(f"Cannot verify unpublished removal journal: {name}") from error
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not (info.st_mode & 0o077)


def finish_deletion_retirement(prefix: Path, operation: str) -> None:
    """Finish journal-only cleanup after a crash following verified retirement."""
    directory = _journal_directory(prefix, operation)
    marker = _retirement_marker(directory)
    with (
        file_guard(_lease(prefix, operation), exclusive=True),
        _pinned_directory(directory.parent) as parent,
    ):
        try:
            os.stat(directory.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError(f"Deletion journal still requires final verification: {directory}")
        observed = _observe_marker(marker, parent)
        if observed is None:
            _check_named_directory(directory.parent, parent)
            os.fsync(parent)
            _check_named_directory(directory.parent, parent)
            return
        with _pinned_directory(marker) as descriptor:
            if not os.path.samestat(observed, os.fstat(descriptor)):
                raise ValueError(f"Deletion retirement marker changed: {marker}")
            _purge_retired_directory(marker, descriptor, parent, operation)


def _observe_marker(marker: Path, parent: int) -> os.stat_result | None:
    try:
        info = os.stat(marker.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(f"Invalid deletion retirement marker: {marker}")
    return info


def _retirement_marker(directory: Path) -> Path:
    return directory.with_name(f".retired-{directory.name}")


def _require_completed(progress: DeletionProgress) -> None:
    if any(entry.state != "completed" for entry in progress.entries):
        raise ValueError("Deletion entries are incomplete")


def _verify_deleted_entries(progress: DeletionProgress) -> None:
    def reject_transition(_: RemovalEntry) -> None:
        raise ValueError("Unexpected change to completed deletion entry")

    for entry in progress.entries:
        remove_entry(entry, record=reject_transition)


def _purge_retired_directory(marker: Path, descriptor: int, parent: int, operation: str) -> None:
    try:
        entries = _directory_entries(marker, descriptor)
        if entries == {_RECORD}:
            _require_completed(_read_progress(descriptor, operation))
            os.fsync(parent)
            _check_named_directory(marker, descriptor)
            _check_named_directory(marker.parent, parent)
            os.unlink(_RECORD, dir_fd=descriptor)
        elif entries:
            raise ValueError(f"Unexpected deletion retirement entries: {marker}")
        os.fsync(descriptor)
        _check_named_directory(marker, descriptor)
        _check_named_directory(marker.parent, parent)
        os.rmdir(marker.name, dir_fd=parent)
        os.fsync(parent)
    except OSError as error:
        error.add_note(f"Cannot complete deletion retirement: {marker}")
        raise


def _directory_entries(path: Path, descriptor: int) -> set[str]:
    try:
        return set(os.listdir(descriptor))
    except OSError as error:
        error.add_note(f"Cannot inspect deletion journal directory: {path}")
        raise


def read_deletions(prefix: Path, operation: str) -> DeletionProgress:
    """Read a consistent journal snapshot without locking or mutating state."""
    directory = _journal_directory(prefix, operation)
    with _pinned_directory(directory) as descriptor:
        progress = _read_progress(descriptor, operation)
        _check_progress_scope(prefix, progress)
        _check_named_directory(directory, descriptor)
        return progress


@contextmanager
def create_deletion_journal(
    prefix: Path, operation: str, models: Path, entries: tuple[RemovalEntry, ...]
) -> Iterator[DeletionJournal]:
    """Publish durable deletion intent before any of its entries can be detached."""
    directory = _journal_directory(prefix, operation)
    progress = DeletionProgress(operation, models, entries)
    if any(entry.state != "pending" for entry in entries):
        raise ValueError("New deletion entries must be pending")
    _check_progress_scope(prefix, progress)
    if models != models.resolve(strict=True):
        raise ValueError(f"Redirected deletion data root: {models}")
    with file_guard(_lease(prefix, operation), exclusive=True):
        _ensure_directory(directory.parent)
        with _publish_intent(directory, progress) as descriptor:
            yield from _borrow_writer(directory, descriptor, progress)


@contextmanager
def _publish_intent(directory: Path, progress: DeletionProgress) -> Iterator[int]:
    completed = replace(
        progress, entries=tuple(replace(entry, state="completed") for entry in progress.entries)
    )
    _encode_bounded(completed)
    staging = directory.with_name(f".new-{uuid4().hex}")
    with _pinned_directory(directory.parent) as parent:
        marker = _retirement_marker(directory)
        if _observe_marker(marker, parent) is not None:
            raise ValueError(f"Deletion retirement requires reconciliation: {marker}")
        try:
            os.mkdir(staging.name, mode=0o700, dir_fd=parent)
        except OSError as error:
            raise OSError(error.errno, "Cannot stage deletion journal", str(staging)) from error
        with _pinned_directory(staging) as descriptor:
            _write_progress(descriptor, progress)
            _check_named_directory(staging, descriptor)
            _check_named_directory(directory.parent, parent)
            try:
                rename_without_replacement(parent, staging.name, directory.name)
            except FileExistsError as error:
                raise ValueError(
                    f"Deletion journal already exists: {progress.operation}"
                ) from error
            os.fsync(parent)
            _check_named_directory(directory, descriptor)
            yield descriptor


@contextmanager
def open_deletion_journal(prefix: Path, operation: str) -> Iterator[DeletionJournal]:
    """Reopen the exact saved entries under the journal's exclusive lease."""
    directory = _journal_directory(prefix, operation)
    with (
        file_guard(_lease(prefix, operation), exclusive=True),
        _pinned_directory(directory) as descriptor,
    ):
        progress = _read_progress(descriptor, operation)
        with _pinned_directory(directory.parent) as parent:
            os.fsync(descriptor)
            os.fsync(parent)
            _check_named_directory(directory.parent, parent)
            _check_named_directory(directory, descriptor)
            if _read_progress(descriptor, operation) != progress:
                raise ValueError("Deletion journal changed during recovery")
        _check_progress_scope(prefix, progress)
        yield from _borrow_writer(directory, descriptor, progress)


def _borrow_writer(
    directory: Path, descriptor: int, progress: DeletionProgress
) -> Iterator[DeletionJournal]:
    journal = DeletionJournal(directory, descriptor, progress)
    try:
        yield journal
    finally:
        journal.close()


def _operation_id(value: str) -> None:
    if re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError("Invalid removal operation ID")


def _journal_directory(prefix: Path, operation: str) -> Path:
    _operation_id(operation)
    return _journal_root(prefix) / operation


def _journal_root(prefix: Path) -> Path:
    if not prefix.is_absolute() or prefix != prefix.resolve():
        raise ValueError(f"Redirected deletion journal prefix: {prefix}")
    return prefix / "operations" / "removal"


def _lease(prefix: Path, operation: str) -> Path:
    return prefix / "locks" / "removal" / f"{operation}.lock"


def _check_progress_scope(prefix: Path, progress: DeletionProgress) -> None:
    models = progress.models
    if models.is_relative_to(prefix) or prefix.is_relative_to(models):
        raise ValueError("Deletion requires separate runtime and model roots")
    protected = (prefix / "operations" / "removal", prefix / "locks")
    for entry in progress.entries:
        if prefix.is_relative_to(entry.path) or any(
            path.is_relative_to(entry.path) or entry.path.is_relative_to(path) for path in protected
        ):
            raise ValueError(f"Deletion entry overlaps journal or locks: {entry.path}")


@contextmanager
def _pinned_directory(path: Path) -> Iterator[int]:
    if path != path.resolve(strict=True):
        raise ValueError(f"Redirected deletion journal directory: {path}")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_named_directory(path, descriptor)
        yield descriptor
    finally:
        os.close(descriptor)


def _check_named_directory(path: Path, descriptor: int) -> None:
    actual = EntryIdentity.observe(os.fstat(descriptor))
    if path != path.resolve(strict=True) or EntryIdentity.observe(path.lstat()) != actual:
        raise ValueError(f"Deletion journal directory changed: {path}")


def _ensure_directory(path: Path) -> None:
    if path == path.parent:
        return
    if path != path.resolve():
        raise ValueError(f"Redirected deletion journal directory: {path}")
    _ensure_directory(path.parent)
    with _pinned_directory(path.parent) as parent:
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            if not stat.S_ISDIR(os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise
        os.fsync(parent)


def _encode(progress: DeletionProgress) -> bytes:
    document = {"schema": 1, **asdict(progress)}
    return json.dumps(document, sort_keys=True, default=str).encode() + b"\n"


def _encode_bounded(progress: DeletionProgress) -> bytes:
    content = _encode(progress)
    if len(content) > _MAX_BYTES:
        raise ValueError("Deletion journal is too large")
    return content


def _write_progress(descriptor: int, progress: DeletionProgress) -> None:
    replace_private_record(descriptor, _RECORD, _encode_bounded(progress))


def _read_progress(descriptor: int, operation: str) -> DeletionProgress:
    content = read_private_record(descriptor, _RECORD, max_bytes=_MAX_BYTES)
    try:
        raw = json.loads(content)
        if raw["schema"] != 1 or raw["operation"] != operation:
            raise ValueError("Invalid deletion journal identity")
        progress = DeletionProgress(
            operation, Path(raw["models"]), tuple(_entry(item) for item in raw["entries"])
        )
        if _encode(progress) != content:
            raise ValueError("Noncanonical deletion journal")
    except (ValueError, LookupError, TypeError) as error:
        raise ValueError(f"Invalid deletion journal {operation}: {error}") from error
    else:
        return progress


def _entry(raw: dict[str, object]) -> RemovalEntry:
    path, quarantine, state = raw["path"], raw["quarantine"], raw["state"]
    if not isinstance(path, str) or not isinstance(quarantine, str):
        raise ValueError("Invalid deletion entry paths")
    if not isinstance(state, str) or state not in {"pending", "detached", "completed"}:
        raise ValueError("Invalid deletion entry state")
    return RemovalEntry(
        Path(path),
        Path(quarantine),
        _identity(raw["parent"]),
        _identity(raw["target"]),
        cast(RemovalState, state),
    )


def _identity(value: object) -> EntryIdentity:
    if not isinstance(value, dict):
        raise ValueError("Invalid deletion entry identity")
    device, inode, kind = (value.get(key) for key in ("device", "inode", "kind"))
    if type(device) is not int or type(inode) is not int or type(kind) is not int:
        raise ValueError("Invalid deletion entry identity")
    if device < 0 or inode <= 0:
        raise ValueError("Invalid deletion entry identity")
    return EntryIdentity(device, inode, kind)
