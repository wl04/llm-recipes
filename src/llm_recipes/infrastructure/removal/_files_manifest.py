"""Bounded physical observations. Ownership must come from independent receipts."""

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import NamedTuple

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.removal import _files_linux

_LIMIT = 512 * 1024
_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_LENGTH = {"blobs": 64, "bundles": 64, "reports": 32, "conversions": 32}
_DIRECTORY = {"bundles": 0o555, "reports": 0o700, "conversions": 0o500}
_FILE = {
    "blobs": (0o400, 0o600),
    "bundles": (0o444, 0o555),
    "reports": (0o400, 0o600),
    "conversions": (0o400,),
}


def require(condition: bool) -> None:
    if not condition:
        raise Problem(Reason.CHANGED, "Removal scope or inventory changed")


def _bounded(size: int) -> None:
    if size > _LIMIT:
        raise Problem(Reason.BLOCKED, "Removal inventory exceeds the approval limit")


class Entry(NamedTuple):
    name: str
    inode: int
    birth: int
    mode: int
    ctime: int
    mtime: int
    size: int
    sha256: str

    @property
    def directory(self) -> bool:
        return stat.S_ISDIR(self.mode)

    @property
    def parent(self) -> str:
        return self.name.rpartition("/")[0]

    def validate_layout(self, kind: str) -> None:
        require(isinstance(self.name, str) and isinstance(self.sha256, str))
        require(all(type(value) is int for value in self[1:-1]))
        require(0 <= self.mode <= 0o177777 and self.size >= 0)
        if not self.name:
            require(self.directory == (kind != "blobs"))
        else:
            require(kind != "blobs" and not (kind == "reports" and self.directory))
        if self.directory:
            require(self.mode == stat.S_IFDIR | _DIRECTORY[kind] and not self.sha256)
        else:
            require(self.mode in {stat.S_IFREG | mode for mode in _FILE[kind]})


class Store(NamedTuple):
    path: Path
    fd: int
    mount: int
    roots: tuple[int, ...]

    def check(self) -> None:
        with opened(self.path.parent.parent, self.path) as live:
            require((live.mount, live.roots) == (self.mount, self.roots))

    def proof(self, entries: list[Entry]) -> str:
        value = canonical([str(self.path), self.roots, entries])
        _bounded(len(value))
        return value

    def approved(self, proof: str) -> list[Entry]:
        require(isinstance(proof, str) and len(proof) <= _LIMIT)
        try:
            payload = json.loads(proof)
            require(
                isinstance(payload, list) and len(payload) == 3 and isinstance(payload[2], list)
            )
            entries = [Entry(*row) for row in payload[2] if isinstance(row, list)]
            require(bool(entries) and self.proof(entries) == proof)
            for entry in entries:
                entry.validate_layout(self.path.parent.name)
                if not entry.directory:
                    require(re.fullmatch("[0-9a-f]{64}", entry.sha256) is not None)
            require(not entries[-1].name and len({e.name for e in entries}) == len(entries))
        except (ValueError, TypeError, RecursionError) as exc:
            raise Problem(Reason.INVALID, "Invalid removal proof") from exc
        return entries

    def stamp(self, fd: int, name: str, sha256: str = "") -> Entry:
        info = os.fstat(fd)
        birth, mount = _files_linux.identity(fd)
        require(mount == self.mount and info.st_dev == self.roots[1] and info.st_uid == os.getuid())
        require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
        return Entry(
            name,
            info.st_ino,
            birth,
            info.st_mode,
            info.st_ctime_ns,
            info.st_mtime_ns,
            info.st_size,
            sha256,
        )


@contextmanager
def opened(data: Path, path: Path) -> Iterator[Store]:
    kind = path.parent.name
    if (
        data.anchor != "/"
        or ".." in data.parts
        or "\x00" in str(data)
        or path.parent.parent != data
        or kind not in _LENGTH
        or len(path.name) != _LENGTH[kind]
        or not re.fullmatch("[0-9a-f]+", path.name)
    ):
        raise Problem(Reason.INVALID, "Invalid managed removal path")
    with ExitStack() as stack:
        fd = os.open("/", _FLAGS | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        for part in data.parts[1:]:
            fd = os.open(part, _FLAGS | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        parent = os.open(kind, _FLAGS | os.O_DIRECTORY, dir_fd=fd)
        stack.callback(os.close, parent)
        root, group = os.fstat(fd), os.fstat(parent)
        for info in (root, group):
            require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
        birth, mount = _files_linux.identity(fd)
        group_birth, group_mount = _files_linux.identity(parent)
        require(root.st_dev == group.st_dev and mount == group_mount)
        roots = (root.st_uid, root.st_dev, root.st_ino, birth, group.st_ino, group_birth)
        yield Store(path, parent, mount, roots)


@contextmanager
def child(parent: int, name: str) -> Iterator[int]:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    require(stat.S_ISDIR(current.st_mode) or stat.S_ISREG(current.st_mode))
    fd = os.open(name, _FLAGS, dir_fd=parent)
    try:
        require(os.path.samestat(current, os.fstat(fd)))
        yield fd
    finally:
        os.close(fd)


def inventory(
    store: Store,
    name: str,
    approved: list[Entry] | None = None,
    *,
    metadata_only: bool = False,
) -> list[Entry]:
    """Postorder gives each interrupted deletion a single possible remaining suffix."""
    entries: list[Entry] = []
    expected = {e.name: e for e in approved or ()}
    names_size = records_size = 0

    def visit(parent: int, component: str, relative: str) -> None:
        nonlocal names_size, records_size
        require(approved is None or relative in expected)
        with child(parent, component) as fd:
            before = store.stamp(fd, relative)
            if approved is None:
                before.validate_layout(store.path.parent.name)
            else:
                original = expected[relative]
                require((before.inode, before.birth) == (original.inode, original.birth))
                require(before.directory == original.directory)
                if not before.directory:
                    require(before.mode == original.mode and before.size == original.size)
            if before.directory:
                names = []
                with os.scandir(fd) as items:
                    for item in items:
                        names_size += len(canonical(item.name))
                        _bounded(names_size)
                        require(item.name.isprintable() and relative.count("/") < 31)
                        names.append(item.name)
                for part in sorted(names):
                    visit(fd, part, f"{relative}/{part}" if relative else part)
            else:
                if metadata_only:
                    digest = expected[relative].sha256
                else:
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                before = before._replace(sha256=digest)
            require(store.stamp(fd, relative, before.sha256) == before)
            current = os.stat(component, dir_fd=parent, follow_symlinks=False)
            require(os.path.samestat(os.fstat(fd), current))
            records_size += len(canonical(before))
            _bounded(records_size)
            entries.append(before)

    visit(store.fd, name, "")
    store.check()
    return entries
