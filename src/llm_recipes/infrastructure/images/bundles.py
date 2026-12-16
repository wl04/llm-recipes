"""Verify staged inputs and publish closed, read-only trees under a private managed root."""

import errno
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import BinaryIO

from llm_recipes.application.runtimes.bundles import (
    MANIFEST,
    Bundle,
    Input,
    check_sha256,
    parse_manifest,
)
from llm_recipes.domain.contracts import Problem, Reason, canonical, digest

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    if path.anchor != "/" or ".." in path.parts or not str(path).isprintable():
        raise Problem(Reason.INVALID, "Use an absolute bundle directory without traversal")
    try:
        fd = os.open("/", _DIRECTORY)
        try:
            for name in path.parts[1:]:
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
def _regular(parent: int, name: str, mode: int | None) -> Iterator[BinaryIO]:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing declared bundle input") from exc
    if not stat.S_ISREG(info.st_mode):
        raise Problem(Reason.INVALID, "Expected a regular bundle input")
    with os.fdopen(os.open(name, _READ, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        # A wheel installer may hard-link files from its cache. Only copies enter the store.
        if not stat.S_ISREG(info.st_mode) or (mode is not None and info.st_nlink != 1):
            raise Problem(Reason.INVALID, "Unsafe bundle input type or link")
        if mode is not None and stat.S_IMODE(info.st_mode) != mode:
            raise Problem(Reason.CHANGED, "Unexpected bundle input permissions")
        yield stream


class _Layout(Enum):
    STAGED = auto()
    SEALED = auto()
    PACKAGED = auto()

    def mode(self, mode: int) -> int:
        return mode & ~0o222 if self is _Layout.SEALED else mode


def _file(
    parent: int, name: str, item: Input, layout: _Layout, output: tuple[int, _Layout] | None
) -> None:
    mode = None if layout is _Layout.PACKAGED else layout.mode(item.mode)
    with _regular(parent, name, mode) as stream, ExitStack() as stack:
        if os.fstat(stream.fileno()).st_size != item.size:
            raise Problem(Reason.CHANGED, "Bundle input size mismatch")
        target = None
        if output is not None:
            fd = os.open(name, _CREATE, 0o600, dir_fd=output[0])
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
        if target is not None and output is not None:
            target.flush()
            os.fchmod(target.fileno(), output[1].mode(item.mode))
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


def _mkdir(parent: int, name: str, *, exist_ok: bool = False) -> None:
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError as exc:
        if not exist_ok:
            raise Problem(Reason.CONFLICT, "Bundle staging collision") from exc
    else:
        if exist_ok:
            os.fsync(parent)


def _bytecode_cache(parent: int, tree: _Tree) -> None:
    helpers = {
        name[:-3] for name, item in tree.items() if name.endswith(".py") and isinstance(item, Input)
    }
    if not helpers:
        raise Problem(Reason.INVALID, "Undeclared bundle input")
    cache = os.open("__pycache__", _DIRECTORY, dir_fd=parent)
    try:
        with os.scandir(cache) as entries:
            for entry in entries:
                match = re.fullmatch(r"(.+)\.cpython-[0-9]+(?:\.opt-[12])?\.pyc", entry.name)
                if (
                    match is None
                    or match[1] not in helpers
                    or not entry.is_file(follow_symlinks=False)
                ):
                    raise Problem(Reason.INVALID, "Undeclared bundle input")
    finally:
        os.close(cache)


def _walk(parent: int, tree: _Tree, layout: _Layout, output: tuple[int, _Layout] | None) -> None:
    if layout is _Layout.SEALED and stat.S_IMODE(os.fstat(parent).st_mode) != 0o555:
        raise Problem(Reason.CHANGED, "Bundle directory is not sealed")
    missing = set(tree)
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            if name == "__pycache__" and name not in tree and layout is _Layout.PACKAGED:
                _bytecode_cache(parent, tree)
                continue
            if name not in missing:
                raise Problem(Reason.INVALID, "Undeclared bundle input")
            missing.remove(name)
            item = tree[name]
            if isinstance(item, Input):
                _file(parent, name, item, layout, output)
                continue
            with ExitStack() as stack:
                child = os.open(name, _DIRECTORY, dir_fd=parent)
                stack.callback(os.close, child)
                dest = None
                if output is not None:
                    _mkdir(output[0], name)
                    fd = os.open(name, _DIRECTORY, dir_fd=output[0])
                    stack.callback(os.close, fd)
                    dest = fd, output[1]
                _walk(child, item, layout, dest)
    if missing:
        raise Problem(Reason.MISSING, "Missing declared bundle input")
    if output is not None:
        if output[1] is _Layout.SEALED:
            os.fchmod(output[0], 0o555)
        os.fsync(output[0])


@contextmanager
def _stage(root: int) -> Iterator[tuple[str, int]]:
    name = ".bundle-" + secrets.token_hex(16)
    _mkdir(root, name)
    fd = os.open(name, _DIRECTORY, dir_fd=root)
    try:
        yield name, fd
    finally:
        try:
            if _exists(root, name):
                _require_same(root, name, fd)
                for _, _, _, directory in os.fwalk(".", dir_fd=fd):
                    os.fchmod(directory, 0o700)
                _require_same(root, name, fd)
                shutil.rmtree(name, dir_fd=root)
        finally:
            os.close(fd)


def _require_same(parent: int, name: str, fd: int) -> None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise Problem(Reason.UNCERTAIN, "Bundle directory disappeared") from exc
    if not os.path.samestat(info, os.fstat(fd)):
        raise Problem(Reason.UNCERTAIN, "Bundle directory replaced; inspect storage")


def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _lock_publication(root: int, expected: str) -> None:
    try:
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EAGAIN, errno.EACCES):
            raise
        raise Problem(Reason.CONFLICT, "Bundle publication busy", expected, "Retry") from exc


class LocalBundles:
    def __init__(
        self,
        root: Path,
        platform: str,
        *,
        authorize: Callable[[], None] | None = None,
        store: str = "",
    ) -> None:
        self._root = root
        self._platform = platform
        self._authorize = authorize
        self._store = store

    def _check(self, parent: int, root: int | None = None) -> None:
        if self._authorize:
            self._authorize()
        if not os.path.samestat(self._root.parent.lstat(), os.fstat(parent)):
            raise Problem(Reason.CHANGED, "Managed data directory changed")
        if root is not None:
            _require_same(parent, self._root.name, root)
            info = os.fstat(root)
            if info.st_dev != os.fstat(parent).st_dev or info.st_uid != os.getuid():
                raise Problem(Reason.CHANGED, "Bundle root identity changed")
            if self._authorize and info.st_mode & 0o022:
                raise Problem(Reason.DENIED, "Bundle root is writable by others")

    @contextmanager
    def _managed(self) -> Iterator[tuple[int, int]]:
        with _directory(self._root.parent) as parent:
            self._check(parent)
            _mkdir(parent, self._root.name, exist_ok=True)
            root = os.open(self._root.name, _DIRECTORY, dir_fd=parent)
            try:
                self._check(parent, root)
                yield parent, root
            finally:
                os.close(root)

    def _read(
        self,
        source: Path,
        expected: str,
        layout: _Layout,
        *,
        output: tuple[int, _Layout] | None = None,
    ) -> Bundle:
        check_sha256(expected)
        with _directory(source) as fd:
            mode = None if layout is _Layout.PACKAGED else layout.mode(0o644)
            with _regular(fd, MANIFEST, mode) as stream:
                raw = stream.read((1 << 20) + 1)
            bundle = parse_manifest(source, raw, expected, self._platform)
            _walk(fd, _inventory(bundle), layout, output)
            return bundle

    def inspect(self, source: Path, expected: str) -> Bundle:
        if self._root.is_relative_to(source):
            raise Problem(Reason.INVALID, "Stage bundles outside the managed root")
        return self._read(source, expected, _Layout.STAGED)

    def verify(self, expected: str) -> Bundle:
        return self._read(self._root / check_sha256(expected), expected, _Layout.SEALED)

    def recover_publication(self, expected: str) -> Bundle | None:
        """Confirm a durable publication or its absence under the digest claim and worker lock."""
        check_sha256(expected)
        with _directory(self._root.parent) as parent, ExitStack() as stack:
            self._check(parent)
            try:
                root = os.open(self._root.name, _DIRECTORY, dir_fd=parent)
            except FileNotFoundError:
                self._check(parent)
                return None
            stack.callback(os.close, root)
            self._check(parent, root)
            _lock_publication(root, expected)
            try:
                published = os.open(expected, _DIRECTORY, dir_fd=root)
            except FileNotFoundError:
                self._check(parent, root)
                return None
            stack.callback(os.close, published)
            bundle = self.verify(expected)
            # A visible rename may precede the original publisher's directory sync.
            os.fsync(root)
            self._check(parent, root)
            _require_same(root, expected, published)
            return bundle

    def ownership(self, bundle: Bundle) -> str | None:
        """Fingerprint a sealed tree for comparison with its publication receipt."""
        if not self._store:
            return None
        stamps: list[tuple[str, int, int, int]] = []

        def record(fd: int, tree: _Tree, prefix: str) -> None:
            stamp = os.fstat(fd)
            stamps.append((prefix, stamp.st_dev, stamp.st_ino, stamp.st_ctime_ns))
            for name, item in tree.items():
                if isinstance(item, Input):
                    try:
                        stamp = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError as exc:
                        raise Problem(Reason.CHANGED, "Bundle inventory unavailable") from exc
                    stamps.append((prefix + name, stamp.st_dev, stamp.st_ino, stamp.st_ctime_ns))
                else:
                    child = os.open(name, _DIRECTORY, dir_fd=fd)
                    try:
                        record(child, item, prefix + name + "/")
                    finally:
                        os.close(child)

        with _directory(self._root / check_sha256(bundle.sha256)) as fd:
            record(fd, _inventory(bundle), "")
        return canonical({"store": self._store, "bundle": bundle.sha256, "tree": digest(stamps)})

    def path(self, expected: str, relative: str) -> Path:
        bundle = self.verify(expected)
        if not any(item.path == relative for item in bundle.files):
            raise Problem(Reason.INVALID, "Not a declared bundle input")
        return bundle.source / relative

    def materialize(self, source: Path, expected: str) -> Bundle:
        return self.publish(source, expected)[0]

    def publish(self, source: Path, expected: str) -> tuple[Bundle, str | None]:
        """Issue removal authority only to the original, uninterrupted publisher."""
        self.inspect(source, expected)
        publishing = False
        try:
            with ExitStack() as stack:
                parent, root = stack.enter_context(self._managed())
                # Only cooperating publishers can write here. Never replace an empty directory.
                _lock_publication(root, expected)
                if _exists(root, expected):
                    return self.verify(expected), None
                name, fd = stack.enter_context(_stage(root))
                self._read(source, expected, _Layout.STAGED, output=(fd, _Layout.SEALED))
                self._check(parent, root)
                _require_same(root, name, fd)
                if _exists(root, expected):
                    raise Problem(Reason.CONFLICT, "Bundle publication changed")
                publishing = True
                try:
                    os.rename(name, expected, src_dir_fd=root, dst_dir_fd=root)
                except OSError:
                    # A local atomic rename cannot have committed with this exact stage intact.
                    self._check(parent, root)
                    _require_same(root, name, fd)
                    publishing = _exists(root, expected)
                    raise
                os.fsync(root)
                self._check(parent, root)
                bundle = self.verify(expected)
                receipt = self.ownership(bundle)
                _require_same(root, expected, fd)
                return bundle, receipt
        except (OSError, Problem) as exc:
            if not publishing:
                raise
            raise Problem(
                Reason.UNCERTAIN,
                "Cannot confirm bundle publication",
                expected,
                "Verify the published bundle and reconcile",
            ) from exc
