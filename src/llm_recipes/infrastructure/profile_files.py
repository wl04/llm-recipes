"""First-use observations and explicit portable profile files."""

import fcntl
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from llm_recipes.application.catalog import Kind
from llm_recipes.application.profiles.portable import parse_portable
from llm_recipes.application.profiles.workspace import Welcome
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.hardware import LinuxHost


def welcome(catalog: Catalog, host: LinuxHost) -> Welcome | None:
    if not catalog.empty():
        return None
    facts = device_info(catalog, host)
    return facts if catalog.empty() else None


def device_info(catalog: Catalog, host: LinuxHost) -> Welcome:
    blockers = []
    try:
        devices = host.gpus()
        if not devices:
            blockers.append("No supported GPU detected")
    except Problem as error:
        devices = ()
        blockers.append(f"GPU: {error.detail}")
    try:
        memory = host.memory()
    except Problem as error:
        memory = None
        blockers.append(f"Host RAM: {error.detail}")
    root = catalog.store.roots.data
    try:
        free = shutil.disk_usage(root).free
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            blockers.append("Data directory access required")
    except OSError:
        free = None
        blockers.append("Data directory space unavailable")
    return Welcome(catalog.identity, devices, memory, free, tuple(blockers))


def read_profile(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Problem(Reason.INVALID, "Expected a regular profile file")
            return stream.read((1 << 20) + 1)
    except (OSError, ValueError) as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot read portable profile") from exc


def _protected(store: Store, path: Path) -> bool:
    roots = store.roots
    protected = (store.authority, roots.state, roots.config, roots.data, roots.cache)
    return any(path.is_relative_to(root) for root in protected)


def write_profile(store: Store, path: Path, content: bytes) -> None:
    try:
        path = path.absolute()
        if path.parent.resolve(strict=True) != path.parent or _protected(store, path):
            raise Problem(Reason.DENIED, "Choose a physical directory outside launcher storage")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(fd)
    except FileExistsError as exc:
        raise Problem(Reason.CONFLICT, "Choose a new output file") from exc
    except (OSError, ValueError) as exc:
        raise Problem(
            Reason.UNAVAILABLE, "Cannot export profile; check for incomplete output"
        ) from exc


@contextmanager
def _directory(store: Store, path: Path) -> Iterator[int]:
    if path.anchor != "/" or ".." in path.parts or not path.name or _protected(store, path):
        raise Problem(Reason.DENIED, "Choose a direct path outside launcher storage")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for component in path.parent.parts[1:]:
            previous, fd = fd, os.open(component, flags, dir_fd=fd)
            os.close(previous)
            info = os.fstat(fd)
            if info.st_uid not in (0, os.getuid()) or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise Problem(Reason.DENIED, "Unsafe ancestor of export directory")
        parent = os.fstat(fd)
        if (
            parent.st_uid != os.getuid()
            or parent.st_mode & 0o022
            or parent.st_mode & 0o700 != 0o700
            or not os.access(".", os.R_OK | os.W_OK | os.X_OK, dir_fd=fd)
        ):
            raise Problem(Reason.DENIED, "Choose a writable directory you control")
        yield fd
    finally:
        os.close(fd)


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_destination(directory: int, name: str, info: os.stat_result) -> bytes:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in (0o600, 0o640, 0o644)
        or not os.access(name, os.R_OK | os.W_OK, dir_fd=directory, follow_symlinks=False)
    ):
        raise Problem(Reason.DENIED, "Choose a writable regular profile you own without links")
    if info.st_size > 1 << 20:
        raise Problem(Reason.INVALID, "Portable profile is too large")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if _stamp(os.fstat(fd)) != _stamp(info):
            raise Problem(Reason.CHANGED, "Profile file replaced")
        return stream.read(info.st_size + 1)


def _inspect(store: Store, path: Path, directory: int, proof: str | None = None) -> str | None:
    identity = store.identity()
    for record in Catalog(store, identity).list(Kind.ARTIFACT):
        if document(record.payload.encode()).get("path") == str(path):
            raise Problem(Reason.DENIED, "Cannot export to a registered artifact")
    parent = os.fstat(directory)
    try:
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        if proof is not None:
            raise Problem(Reason.CHANGED, "Reviewed profile file is missing") from None
        result = None
    else:
        raw = _read_destination(directory, path.name, info)
        result = digest(
            (
                identity,
                str(path),
                parent.st_dev,
                parent.st_ino,
                _stamp(info),
                sha256(raw).hexdigest(),
            )
        )
        if proof is not None and proof != result:
            raise Problem(Reason.CHANGED, "Review the changed export destination")
        parse_portable(raw)
        current_file = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if len(raw) != info.st_size or _stamp(current_file) != _stamp(info):
            raise Problem(Reason.CHANGED, "Profile file changed during inspection")
    with _directory(store, path) as current:
        if not os.path.samestat(parent, os.fstat(current)):
            raise Problem(Reason.CHANGED, "Export directory changed")
    return result


def export_destination(store: Store, path: Path) -> str | None:
    """Inspect the selected file without accepting a link or resolving local matches."""
    try:
        path = path.absolute()
        with _directory(store, path) as directory:
            return _inspect(store, path, directory)
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Cannot access export destination") from exc
    except (OSError, ValueError) as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect export destination") from exc


def _stage(directory: int, content: bytes) -> tuple[str, os.stat_result]:
    name = f".profile-{uuid4()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        staged = os.fstat(fd)
        if stat.S_IMODE(staged.st_mode) != 0o600 or staged.st_nlink != 1:
            raise Problem(Reason.DENIED, "Cannot stage a private profile")
        os.fsync(fd)
    return name, staged


def replace_profile(store: Store, path: Path, content: bytes, proof: str) -> None:
    """Serialize cooperating publishers. Rename is atomic but not conditional on the inode.

    The managing account must not modify either name between the final checks and rename.
    Leave interrupted staging files for inspection rather than deleting by name.
    """
    if not proof:
        raise Problem(Reason.CHANGED, "Review the export destination before replacing")
    parse_portable(content)
    publishing = False
    try:
        path = path.absolute()
        with _directory(store, path) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _inspect(store, path, directory, proof)
            temporary, staged = _stage(directory, content)
            _inspect(store, path, directory, proof)
            current = os.stat(temporary, dir_fd=directory, follow_symlinks=False)
            if _stamp(current) != _stamp(staged):
                raise Problem(Reason.CHANGED, "Staged profile changed before replacement")
            publishing = True
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
            with _directory(store, path) as parent:
                published = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(published, staged):
                    raise Problem(Reason.CHANGED, "Published file changed")
    except (OSError, ValueError, Problem, KeyboardInterrupt) as exc:
        if publishing:
            raise Problem(Reason.UNCERTAIN, "Inspect export destination before retrying") from exc
        if isinstance(exc, (Problem, KeyboardInterrupt)):
            raise
        if isinstance(exc, BlockingIOError):
            raise Problem(Reason.BLOCKED, "Export directory is busy") from exc
        if isinstance(exc, PermissionError):
            raise Problem(Reason.DENIED, "Cannot access export destination") from exc
        raise Problem(
            Reason.UNAVAILABLE, "Cannot replace profile; inspect export directory"
        ) from exc
