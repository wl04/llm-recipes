"""Verify staged inputs and publish closed, read-only trees under a private managed root."""

import errno
import fcntl
import hashlib
import os
import secrets
import shutil
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from llm_recipes.application.runtimes.bundles import (
    MANIFEST,
    Bundle,
    Input,
    check_sha256,
    parse_manifest,
)
from llm_recipes.domain.contracts import Problem, Reason

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


@contextmanager
def _directory(path: Path, *, create: bool = False) -> Iterator[int]:
    if path.anchor != "/" or ".." in path.parts or not str(path).isprintable():
        raise Problem(Reason.INVALID, "Use an absolute bundle directory without traversal")
    try:
        fd = os.open("/", _DIRECTORY)
        try:
            for name in path.parts[1:]:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                child = os.open(name, _DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Bundle input missing") from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Bundle access denied") from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Problem(Reason.INVALID, "Unsafe bundle path") from exc
        raise Problem(Reason.UNAVAILABLE, "Bundle storage unavailable") from exc


@contextmanager
def _regular(parent: int, name: str, mode: int) -> Iterator[BinaryIO]:
    if not stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
        raise Problem(Reason.INVALID, "Expected a regular bundle input")
    with os.fdopen(os.open(name, _READ, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem(Reason.INVALID, "Unsafe bundle input type or link")
        if stat.S_IMODE(info.st_mode) != mode:
            raise Problem(Reason.CHANGED, "Unexpected bundle input permissions")
        yield stream


def _file(parent: int, name: str, item: Input, sealed: bool, output: int | None) -> None:
    readonly = item.mode & ~0o222
    with _regular(parent, name, readonly if sealed else item.mode) as stream, ExitStack() as stack:
        if os.fstat(stream.fileno()).st_size != item.size:
            raise Problem(Reason.CHANGED, "Bundle input size mismatch")
        target = None
        if output is not None:
            fd = os.open(name, _CREATE, 0o600, dir_fd=output)
            target = stack.enter_context(os.fdopen(fd, "wb"))
        digest = hashlib.sha256()
        remaining = item.size
        while chunk := stream.read(min(remaining + 1, 1 << 20)):
            remaining -= len(chunk)
            if remaining < 0:
                raise Problem(Reason.CHANGED, "Bundle input grew during verification")
            digest.update(chunk)
            if target is not None:
                target.write(chunk)
        if remaining or digest.hexdigest() != item.sha256:
            raise Problem(Reason.CHANGED, "Bundle input digest mismatch")
        if target is not None:
            target.flush()
            os.fchmod(target.fileno(), readonly)
            os.fsync(target.fileno())


type _Tree = dict[str, Input | _Tree]


def _inventory(bundle: Bundle) -> _Tree:
    tree: _Tree = {
        MANIFEST: Input(MANIFEST, "manifest", 0o644, bundle.manifest_size, bundle.sha256)
    }
    for item in bundle.files:
        *parents, name = item.path.split("/")
        node = tree
        for parent in parents:
            child = node.setdefault(parent, {})
            if isinstance(child, Input):
                raise Problem(Reason.INVALID, "Conflicting inventory paths")
            node = child
        node[name] = item
    return tree


def _walk(parent: int, tree: _Tree, sealed: bool, output: int | None) -> None:
    if sealed and stat.S_IMODE(os.fstat(parent).st_mode) != 0o555:
        raise Problem(Reason.CHANGED, "Bundle directory is not sealed")
    missing = set(tree)
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            if name not in missing:
                raise Problem(Reason.INVALID, "Undeclared bundle input")
            missing.remove(name)
            item = tree[name]
            if isinstance(item, Input):
                _file(parent, name, item, sealed, output)
                continue
            with ExitStack() as stack:
                child = os.open(name, _DIRECTORY, dir_fd=parent)
                stack.callback(os.close, child)
                dest = None
                if output is not None:
                    os.mkdir(name, 0o700, dir_fd=output)
                    dest = os.open(name, _DIRECTORY, dir_fd=output)
                    stack.callback(os.close, dest)
                _walk(child, item, sealed, dest)
    if missing:
        raise Problem(Reason.MISSING, "Missing declared bundle input")
    if output is not None:
        os.fchmod(output, 0o555)
        os.fsync(output)


@contextmanager
def _stage(root: int) -> Iterator[tuple[str, int]]:
    name = ".bundle-" + secrets.token_hex(16)
    os.mkdir(name, 0o700, dir_fd=root)
    try:
        fd = os.open(name, _DIRECTORY, dir_fd=root)
        try:
            yield name, fd
        finally:
            os.close(fd)
    finally:
        if _exists(root, name):
            for _, _, _, directory in os.fwalk(name, dir_fd=root):
                os.fchmod(directory, 0o700)
            shutil.rmtree(name, dir_fd=root)


def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


class LocalBundles:
    def __init__(self, root: Path, platform: str) -> None:
        self._root = root
        self._platform = platform

    def _read(
        self, source: Path, expected: str, *, sealed: bool, output: int | None = None
    ) -> Bundle:
        check_sha256(expected)
        with _directory(source) as fd:
            with _regular(fd, MANIFEST, 0o444 if sealed else 0o644) as stream:
                raw = stream.read((1 << 20) + 1)
            bundle = parse_manifest(source, raw, expected, self._platform)
            _walk(fd, _inventory(bundle), sealed, output)
            return bundle

    def inspect(self, source: Path, expected: str) -> Bundle:
        if self._root.is_relative_to(source):
            raise Problem(Reason.INVALID, "Stage bundles outside the managed root")
        return self._read(source, expected, sealed=False)

    def verify(self, expected: str) -> Bundle:
        return self._read(self._root / check_sha256(expected), expected, sealed=True)

    def path(self, expected: str, relative: str) -> Path:
        bundle = self.verify(expected)
        if not any(item.path == relative for item in bundle.files):
            raise Problem(Reason.INVALID, "Not a declared bundle input")
        return bundle.source / relative

    def materialize(self, source: Path, expected: str) -> Bundle:
        self.inspect(source, expected)
        with _directory(self._root, create=True) as root:
            # Only cooperating publishers can write here. Never rename over an empty directory.
            try:
                fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                raise Problem(
                    Reason.CONFLICT, "Bundle publication busy", expected, "Retry"
                ) from exc
            if _exists(root, expected):
                return self.verify(expected)
            with _stage(root) as (name, fd):
                self._read(source, expected, sealed=False, output=fd)
                if _exists(root, expected) or not os.path.samestat(
                    os.stat(name, dir_fd=root, follow_symlinks=False), os.fstat(fd)
                ):
                    raise Problem(Reason.CONFLICT, "Bundle publication changed")
                os.rename(name, expected, src_dir_fd=root, dst_dir_fd=root)
                try:
                    os.fsync(root)
                    return self.verify(expected)
                except (OSError, Problem) as exc:
                    raise Problem(
                        Reason.UNCERTAIN,
                        "Cannot confirm bundle publication",
                        expected,
                        "Verify the published bundle and reconcile",
                    ) from exc
