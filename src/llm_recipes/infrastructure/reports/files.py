"""Bounded evidence snapshots from private directories, without following links."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from llm_recipes.domain.contracts import Problem, Reason

LIMITS = {
    "results.json": 16 << 20,
    "telemetry.jsonl": 8 << 20,
    "results.html": 16 << 20,
    "benchmark.json": 128 << 10,
    "execution.log": 1 << 10,
}
MAX_ATTEMPTS = 32
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def errors() -> Iterator[None]:
    try:
        yield
    except FileExistsError as exc:
        raise Problem(Reason.CONFLICT, "Report destination already exists") from exc
    except FileNotFoundError as exc:
        raise Problem(Reason.CHANGED, "Report location or artifact is missing") from exc
    except BlockingIOError as exc:
        raise Problem(Reason.BLOCKED, "Report storage is busy") from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Cannot access report files") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot access report storage") from exc
    except ValueError as exc:
        raise Problem(Reason.INVALID, "Invalid report input") from exc


@contextmanager
def _parent(path: Path) -> Iterator[int]:
    if path.anchor != "/" or ".." in path.parts:
        raise Problem(Reason.INVALID, "Use an absolute, direct report location")
    fd = os.open("/", _DIRECTORY)
    try:
        for part in path.parts[1:]:
            previous, fd = fd, os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(previous)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise Problem(Reason.DENIED, "Unsafe report parent")
        yield fd
    finally:
        os.close(fd)


def _mkdir(parent: int, name: str) -> None:
    os.mkdir(name, 0o700, dir_fd=parent)
    os.fsync(parent)


@contextmanager
def _private(parent: int, name: str, *, create: bool = False) -> Iterator[int]:
    if create:
        _mkdir(parent, name)
    fd = os.open(name, _DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Problem(Reason.DENIED, "Report directory must be private")
        if create:
            with os.scandir(fd) as entries:
                if next(entries, None):
                    raise Problem(Reason.CHANGED, "Report destination is not empty")
        yield fd
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not os.path.samestat(info, current) or info.st_mode != current.st_mode:
            raise Problem(Reason.CHANGED, "Report directory replaced")
    finally:
        os.close(fd)


@contextmanager
def report(data: Path, name: str, *, create: bool = False) -> Iterator[int]:
    with _parent(data) as parent:
        if create:
            with suppress(FileExistsError):
                _mkdir(parent, "reports")
        with _private(parent, "reports") as root:
            if create:
                fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with os.scandir(root) as entries:
                    for count, _ in enumerate(entries, 1):
                        if count >= MAX_ATTEMPTS:
                            raise Problem(Reason.BLOCKED, "Report retention limit reached")
            with _private(root, name, create=create) as directory:
                yield directory


class Stamp(NamedTuple):
    device: int
    inode: int
    ctime_ns: int
    size: int


def _stamp(info: os.stat_result) -> Stamp:
    return Stamp(info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)


def _status(directory: int, name: str) -> Stamp:
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
        or info.st_nlink != 1
        or info.st_size > LIMITS[name]
    ):
        raise Problem(Reason.CHANGED, "Unsafe or oversized report artifact")
    return _stamp(info)


def inventory(directory: int) -> dict[str, Stamp]:
    records: dict[str, Stamp] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name not in LIMITS:
                raise Problem(Reason.CHANGED, "Unexpected report artifact")
            records[entry.name] = _status(directory, entry.name)
    return records


def read(directory: int, name: str, expected: Stamp, *, sync: bool = False) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if _stamp(os.fstat(fd)) != expected:
            raise Problem(Reason.CHANGED, "Report artifact replaced")
        raw = stream.read(expected.size + 1)
        if sync:
            os.fsync(fd)
        if len(raw) != expected.size or _status(directory, name) != expected:
            raise Problem(Reason.CHANGED, "Report artifact changed while reading")
        return raw


def write(directory: int, name: str, raw: bytes) -> None:
    if len(raw) > LIMITS[name]:
        raise Problem(Reason.INVALID, "Report output exceeds its size limit")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(fd)


@dataclass(frozen=True)
class Snapshot:
    directory: Stamp
    proofs: dict[str, tuple[Stamp, str]]
    contents: dict[str, bytes]


def snapshot(directory: int, *, sync: bool = False) -> Snapshot:
    initial = _stamp(os.fstat(directory))
    files = inventory(directory)
    contents = {name: read(directory, name, stamp, sync=sync) for name, stamp in files.items()}
    proofs = {name: (files[name], sha256(raw).hexdigest()) for name, raw in contents.items()}
    if sync:
        os.fsync(directory)
    if inventory(directory) != files or _stamp(os.fstat(directory)) != initial:
        raise Problem(Reason.CHANGED, "Report inventory changed")
    return Snapshot(initial, proofs, contents)


def export(target: Path, contents: dict[str, bytes]) -> None:
    with _parent(target.parent) as parent, _private(parent, target.name, create=True) as directory:
        for name, raw in contents.items():
            write(directory, name, raw)
        if snapshot(directory, sync=True).contents != contents:
            raise Problem(Reason.CHANGED, "Report export changed")
