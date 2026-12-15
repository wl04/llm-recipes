"""Ownership evidence for a copied standalone Docker build context."""

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from build_runtime import FrozenBuildInput
from private_records import MAX_METADATA_BYTES, read_bounded_record, replace_private_record

CONTEXT_RECEIPT = "context-ownership.json"
SCRATCH_CLEANUP = "context-cleanup.json"
MAX_CONTEXT_ENTRIES = 4096
MAX_CONTEXT_BYTES = 8 * 1024 * 1024


class ContextOwnershipLimit(ValueError):
    """The context is buildable, but too large for the bounded cleanup receipt."""


@dataclass(frozen=True)
class ContextEntry:
    relative: str
    device: int
    inode: int
    mode: int
    size: int
    updated_ns: int
    digest: str

    def __post_init__(self) -> None:
        path = PurePosixPath(self.relative)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != self.relative:
            raise ValueError("Invalid relative path in copied context")
        if any(
            type(value) is not int or value < 0
            for value in (self.device, self.inode, self.mode, self.size, self.updated_ns)
        ):
            raise ValueError("Invalid copied context entry identity")
        if self.is_directory:
            if self.digest or self.size or self.updated_ns:
                raise ValueError("Invalid copied context directory")
        elif not stat.S_ISREG(self.mode) or not re.fullmatch(r"[0-9a-f]{64}", self.digest):
            raise ValueError("Invalid copied context file")

    @property
    def is_directory(self) -> bool:
        return stat.S_ISDIR(self.mode)


@contextmanager
def _open(path: str | Path, flags: int, *, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, flags | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_nlink)


def inspect_context(context: Path) -> tuple[ContextEntry, ...]:
    """Observe a small local tree without following symlinks or accepting shared files."""
    if context.parent.resolve() != context.parent:
        raise ValueError("Redirected build context parent")
    entries: list[ContextEntry] = []
    total_bytes = 0

    def observe(directory: int, relative: PurePosixPath, device: int) -> None:
        nonlocal total_bytes
        info = os.fstat(directory)
        if info.st_dev != device:
            raise ValueError("Build context crosses filesystem boundaries")
        if info.st_uid != os.geteuid():
            raise ValueError("Build context directory is not owned by this user")
        entries.append(
            ContextEntry(relative.as_posix(), device, info.st_ino, info.st_mode, 0, 0, "")
        )
        with os.scandir(directory) as children:
            for child in children:
                if len(entries) >= MAX_CONTEXT_ENTRIES:
                    raise ContextOwnershipLimit("Build context contains too many entries")
                child_path = relative / child.name
                named = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(named.st_mode):
                    with _open(child.name, os.O_DIRECTORY, parent=directory) as nested:
                        if not os.path.samestat(named, os.fstat(nested)):
                            raise ValueError(f"Build context changed: {child_path}")
                        observe(nested, child_path, device)
                    continue
                if not stat.S_ISREG(named.st_mode) or named.st_nlink != 1 or named.st_dev != device:
                    raise ValueError(f"Unexpected or shared entry in build context: {child_path}")
                total_bytes += named.st_size
                if total_bytes > MAX_CONTEXT_BYTES:
                    raise ContextOwnershipLimit("Build context is too large")
                with _open(child.name, 0, parent=directory) as file:
                    identity = _file_identity(named)
                    if _file_identity(os.fstat(file)) != identity:
                        raise ValueError(f"Build context changed: {child_path}")
                    with os.fdopen(os.dup(file), "rb") as stream:
                        content = stream.read(named.st_size + 1)
                    try:
                        current = os.stat(child.name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError as error:
                        raise ValueError(f"Build context changed: {child_path}") from error
                    if len(content) != named.st_size or _file_identity(current) != identity:
                        raise ValueError(f"Build context changed: {child_path}")
                entries.append(
                    ContextEntry(
                        child_path.as_posix(),
                        device,
                        named.st_ino,
                        named.st_mode,
                        named.st_size,
                        named.st_ctime_ns,
                        hashlib.sha256(content).hexdigest(),
                    )
                )

    with _open(context, os.O_DIRECTORY) as directory:
        info = os.fstat(directory)
        observe(directory, PurePosixPath("."), info.st_dev)
        if not os.path.samestat(info, context.lstat()):
            raise ValueError(f"Build context changed: {context}")
    return tuple(sorted(entries, key=lambda entry: entry.relative))


def verify_context(
    context: Path, approved: tuple[ContextEntry, ...], *, partially_removed: bool = False
) -> None:
    observed = inspect_context(context)
    matches = set(observed) <= set(approved) if partially_removed else observed == approved
    if not matches:
        raise ValueError(f"Build context changed: {context}")


def record_build_context(attempt: Path, inputs: tuple[FrozenBuildInput, ...]) -> None:
    """Bind the copied context to the frozen inputs before Docker can use it."""
    entries = inspect_context(attempt / "container")
    expected = {(item.relative, item.mode, item.digest) for item in inputs}
    actual = {(entry.relative, stat.S_IMODE(entry.mode), entry.digest) for entry in entries}
    if actual != expected:
        raise ValueError("Copied build context differs from its approved inputs")
    content = json.dumps({"schema": 1, "entries": [asdict(entry) for entry in entries]}).encode()
    if len(content) > MAX_METADATA_BYTES:
        raise ContextOwnershipLimit("Build context ownership record is too large")
    with _open(attempt, os.O_DIRECTORY) as descriptor:
        replace_private_record(descriptor, CONTEXT_RECEIPT, content)


def read_context_receipt(attempt: Path) -> tuple[ContextEntry, ...]:
    """Read recorded ownership without treating missing evidence as an owned tree."""
    content = read_bounded_record(attempt / CONTEXT_RECEIPT)
    try:
        value = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError("Unreadable build context ownership record") from error
    if (
        not isinstance(value, dict)
        or type(value.get("schema")) is not int
        or value["schema"] != 1
        or not isinstance(value.get("entries"), list)
        or not 1 <= len(value["entries"]) <= MAX_CONTEXT_ENTRIES
    ):
        raise ValueError("Unsupported build context ownership record")
    try:
        entries = tuple(ContextEntry(**item) for item in value["entries"])
    except TypeError as error:
        raise ValueError("Invalid build context ownership record") from error
    names = {entry.relative for entry in entries}
    if (
        not any(entry.relative == "." and entry.is_directory for entry in entries)
        or len(names) != len(entries)
        or entries != tuple(sorted(entries, key=lambda entry: entry.relative))
    ):
        raise ValueError("Invalid build context ownership record")
    return entries


def require_finished_scratch_cleanup(attempt: Path) -> None:
    """Keep the current attempt reachable while a reviewed cleanup is interrupted."""
    try:
        content = read_bounded_record(attempt / SCRATCH_CLEANUP)
    except FileNotFoundError:
        return
    try:
        record = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError("Unreadable build scratch cleanup record") from error
    if (
        not isinstance(record, dict)
        or type(record.get("schema")) is not int
        or record["schema"] != 1
        or record.get("attempt") != attempt.name
        or record.get("state") != "completed"
    ):
        raise ValueError("Finish build scratch cleanup before retrying")
