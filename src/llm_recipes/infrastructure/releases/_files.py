"""Physical release files and local evidence under a private, manager-owned root."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason

from ._shim import seal as seal

_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def directory(path: Path) -> Iterator[int]:
    """Pin the directory without resolving symlinks in any path component."""
    if not path.is_absolute() or ".." in path.parts:
        raise Problem(Reason.INVALID, "Expected an absolute physical release path")
    current = os.open("/", _READ | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _READ | os.O_DIRECTORY, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def read(parent: int, name: str, limit: int) -> bytes:
    with os.fdopen(os.open(name, _READ, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Problem(Reason.INVALID, "Unsafe or oversized release file")
        contents = stream.read(info.st_size + 1)
        if len(contents) != info.st_size:
            raise Problem(Reason.CHANGED, "Release file changed while reading")
        return contents


def create(path: Path, contents: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(contents)
