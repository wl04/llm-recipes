"""Physical release files and local evidence under a private, manager-owned root."""

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason, canonical

_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_MAX_ENTRIES = 32_768
_MAX_BYTES = 512 << 20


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


def seal(destination: Path, expected: str) -> bytes:
    """Bind the nonrelocatable tree to this path, file identities and trusted manifest."""
    digest = hashlib.sha256(canonical((str(destination), expected)).encode())
    remaining = _MAX_BYTES
    entries = _MAX_ENTRIES

    def visit(path: Path, depth: int) -> None:
        nonlocal remaining, entries
        entries -= 1
        info = path.lstat()
        mode = info.st_mode
        if entries < 0 or depth > 64 or info.st_uid != os.getuid():
            raise Problem(Reason.INVALID, "Invalid private release tree")
        relative = str(path.relative_to(destination))
        if stat.S_ISLNK(mode):
            if relative != "env/lib64" or os.readlink(path) != "lib":
                raise Problem(Reason.INVALID, "Unexpected link in staged release")
        elif mode & 0o022 or (not depth and stat.S_IMODE(mode) != 0o700):
            raise Problem(Reason.INVALID, "Unsafe permissions on staged release")
        # Creating the seal changes the root directory's timestamps.
        identity = (relative, info.st_dev, info.st_ino, mode, info.st_ctime_ns if depth else 0)
        digest.update(canonical(identity).encode())
        if stat.S_ISDIR(mode):
            children: list[str] = []
            with os.scandir(path) as directory_entries:
                for entry in directory_entries:
                    if not depth and entry.name == "seal":
                        continue
                    if len(children) >= entries:
                        raise Problem(Reason.INVALID, "Too many staged files")
                    children.append(entry.name)
            for name in sorted(children):
                visit(path / name, depth + 1)
        elif stat.S_ISREG(mode):
            remaining -= info.st_size
            if info.st_nlink != 1 or remaining < 0:
                raise Problem(Reason.INVALID, "Unsafe or oversized staged file")
            with os.fdopen(os.open(path, _READ), "rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        elif not stat.S_ISLNK(mode):
            raise Problem(Reason.INVALID, "Unexpected staged file type")

    visit(destination, 0)
    return digest.hexdigest().encode()
