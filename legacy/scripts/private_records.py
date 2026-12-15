"""Atomically publish bounded lifecycle records in a pinned private directory."""

import os
import stat
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

MAX_METADATA_BYTES = 4 * 1024 * 1024


def replace_private_record(directory: int, name: str, content: bytes) -> None:
    """Sync file contents and the directory entry before returning."""
    _require_leaf(name)
    temporary = f".record-{uuid4().hex}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def read_private_record(directory: int, name: str, *, max_bytes: int) -> bytes:
    """Read a regular record without following links or waiting on special files."""
    _require_leaf(name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(name, flags, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Private record is not a regular file: {name}")
        content = stream.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError(f"Private record exceeds {max_bytes} bytes: {name}")
    return content


def read_bounded_record(path: Path, *, max_bytes: int = MAX_METADATA_BYTES) -> bytes:
    """Read small metadata without following redirected paths or blocking on a FIFO."""
    path = path.absolute()
    if path.parent.resolve() != path.parent:
        raise ValueError(f"Redirected metadata directory: {path.parent}")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return read_private_record(directory, path.name, max_bytes=max_bytes)
    finally:
        os.close(directory)


def _require_leaf(name: str) -> None:
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ValueError("Private records require a single filename")
