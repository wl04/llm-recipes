"""No-replace local imports bound to Linux directory handles."""

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.rename import exclusive_between
from llm_recipes.infrastructure.storage.blobs import require_external

type Stamp = tuple[int, int, int, int, int]
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW
_CHUNK_BYTES = 1 << 20
_NO_EFFECT: dict[int | None, Reason] = {
    errno.EACCES: Reason.DENIED,
    errno.EPERM: Reason.DENIED,
    errno.ENOENT: Reason.MISSING,
    errno.ENOTDIR: Reason.CHANGED,
    errno.ELOOP: Reason.CHANGED,
    errno.EEXIST: Reason.CONFLICT,
    errno.ENOTEMPTY: Reason.CONFLICT,
    errno.EXDEV: Reason.UNSUPPORTED,
    errno.EOPNOTSUPP: Reason.UNSUPPORTED,
    errno.ENOSYS: Reason.UNSUPPORTED,
    errno.EINVAL: Reason.UNSUPPORTED,
    errno.EROFS: Reason.DENIED,
    errno.ENOSPC: Reason.UNAVAILABLE,
    errno.EDQUOT: Reason.UNAVAILABLE,
    errno.EMLINK: Reason.UNAVAILABLE,
}


def _check_path(path: Path) -> None:
    if not path.name or "\0" in os.fspath(path):
        raise Problem(Reason.INVALID, "Invalid import file path")
    if path.anchor != "/" or ".." in path.parts:
        raise Problem(Reason.CHANGED, "Import path is not canonical")


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    parent = os.open("/", os.O_PATH | _DIRECTORY)
    try:
        for name in path.parts[1:]:
            child = os.open(name, os.O_PATH | _DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        directory = os.open(".", os.O_RDONLY | _DIRECTORY, dir_fd=parent)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(parent)


@contextmanager
def _preflight_errors() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise Problem(
            _NO_EFFECT.get(exc.errno, Reason.UNAVAILABLE), "Import file unavailable"
        ) from exc


def _stamp(info: os.stat_result) -> Stamp:
    if not stat.S_ISREG(info.st_mode):
        raise Problem(Reason.CHANGED, "Import entry is not a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class _Entry:
    path: Path
    parent: int

    def info(self) -> os.stat_result:
        return os.stat(self.path.name, dir_fd=self.parent, follow_symlinks=False)

    def absent(self) -> bool:
        try:
            self.info()
        except FileNotFoundError:
            return True
        return False

    def check_parent(self) -> None:
        try:
            with _directory(self.path.parent) as current:
                if os.path.samestat(os.fstat(self.parent), os.fstat(current)):
                    return
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise Problem(Reason.CHANGED, "Import directory changed") from exc
        raise Problem(Reason.CHANGED, "Import directory changed")

    def check_stamp(self, fd: int, expected: Stamp) -> None:
        try:
            if _stamp(self.info()) == _stamp(os.fstat(fd)) == expected:
                return
        except FileNotFoundError as exc:
            raise Problem(Reason.CHANGED, "Import file disappeared") from exc
        raise Problem(Reason.CHANGED, "Import file changed")

    @contextmanager
    def open_source(self) -> Iterator[tuple[int, Stamp]]:
        expected = _stamp(self.info())
        fd = os.open(
            self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.parent
        )
        try:
            require_external(fd)
            self.check_stamp(fd, expected)
            self.check_parent()
            yield fd, expected
        finally:
            os.close(fd)


def stamp(path: Path) -> Stamp:
    """Read a canonical, external regular file's device, inode, size, mtime and ctime."""
    _check_path(path)
    with (
        _preflight_errors(),
        _directory(path.parent) as parent,
        _Entry(path, parent).open_source() as (_, identity),
    ):
        return identity


def _check_cancelled(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise Problem(Reason.BLOCKED, "Local import cancelled")


def staging_path(destination: Path, mode: str) -> Path:
    """Return the private sibling name reserved for an interrupted copy or move."""
    if mode not in ("copy", "move"):
        raise Problem(Reason.INVALID, "Import mode does not use a staging entry")
    _check_path(destination)
    name_hash = hashlib.sha256(os.fsencode(destination.name)).hexdigest()
    suffix = "part" if mode == "copy" else "move"
    return destination.with_name(f".import-{name_hash}.{suffix}")


@contextmanager
def _effect_errors() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise Problem(Reason.UNSUPPORTED, "Import mode requires the same mount") from exc
        reason = _NO_EFFECT.get(exc.errno, Reason.UNCERTAIN)
        detail = (
            "Import effect unconfirmed" if reason == Reason.UNCERTAIN else "Import effect refused"
        )
        raise Problem(reason, detail) from exc


@contextmanager
def _after_effect() -> Iterator[None]:
    try:
        yield
    except (OSError, Problem) as exc:
        raise Problem(Reason.UNCERTAIN, "Import publication unconfirmed") from exc


def _rename(source: _Entry, destination: _Entry) -> None:
    with _effect_errors():
        exclusive_between(
            source.parent, source.path.name, destination.parent, destination.path.name
        )


def _sync_parents(source: _Entry, destination: _Entry) -> None:
    os.fsync(destination.parent)
    if source.path.parent != destination.path.parent:
        os.fsync(source.parent)


def _after_metadata_change(entry: _Entry, fd: int, expected: Stamp) -> Stamp:
    # Rename and hard link can update ctime on the published inode.
    actual = _stamp(os.fstat(fd))
    if actual[:4] != expected[:4]:
        raise Problem(Reason.CHANGED, "Import file changed")
    entry.check_stamp(fd, actual)
    return actual


def _publish_rename(source: _Entry, destination: _Entry, fd: int, expected: Stamp) -> Stamp:
    destination.check_parent()
    source.check_stamp(fd, expected)
    _rename(source, destination)
    with _after_effect():
        os.fsync(destination.parent)
        destination.check_parent()
        if not source.absent():
            raise Problem(Reason.CHANGED, "Import staging name was reused")
        return _after_metadata_change(destination, fd, expected)


def _link_descriptor(fd: int, destination: _Entry) -> None:
    descriptor = f"/proc/self/fd/{fd}"
    try:
        if not os.path.samestat(os.stat(descriptor), os.fstat(fd)):
            raise Problem(Reason.UNSUPPORTED, "Descriptor-bound link unavailable")
    except OSError as exc:
        raise Problem(Reason.UNSUPPORTED, "Descriptor-bound link unavailable") from exc
    with _effect_errors():
        # A destination dir_fd selects linkat; follow only the procfs descriptor link.
        os.link(
            descriptor, destination.path.name, dst_dir_fd=destination.parent, follow_symlinks=True
        )


def _publish_link(
    source: _Entry, destination: _Entry, fd: int, expected: Stamp, mode: str
) -> Stamp:
    source.check_parent()
    destination.check_parent()
    source.check_stamp(fd, expected)
    if mode == "hard-link":
        _link_descriptor(fd, destination)
    else:
        with _effect_errors():
            os.symlink(source.path, destination.path.name, dir_fd=destination.parent)

    with _after_effect():
        os.fsync(destination.parent)
        source.check_parent()
        destination.check_parent()
        if mode == "hard-link":
            actual = _after_metadata_change(destination, fd, expected)
            source.check_stamp(fd, actual)
            return actual
        if os.readlink(destination.path.name, dir_fd=destination.parent) != str(source.path):
            raise Problem(Reason.CHANGED, "Import symbolic link changed")
        source.check_stamp(fd, expected)
        return expected


def _move_unconfirmed(quarantine: _Entry) -> Problem:
    return Problem(
        Reason.UNCERTAIN,
        "Move could not be confirmed; inspect the source, destination and quarantine",
        resource=str(quarantine.path),
    )


def _restore_move(source: _Entry, quarantine: _Entry, captured_fd: int) -> None:
    try:
        source.check_parent()
        quarantine.check_parent()
        if not os.path.samestat(quarantine.info(), os.fstat(captured_fd)):
            raise Problem(Reason.CHANGED, "Move quarantine changed")
        _rename(quarantine, source)
        _sync_parents(quarantine, source)
        source.check_parent()
        quarantine.check_parent()
        if not quarantine.absent() or not os.path.samestat(source.info(), os.fstat(captured_fd)):
            raise Problem(Reason.CHANGED, "Move restoration changed")
    except (OSError, Problem) as exc:
        if isinstance(exc, Problem) and exc.reason == Reason.CONFLICT:
            raise Problem(
                Reason.UNCERTAIN,
                "Move source name is occupied; captured entry retained in quarantine",
                resource=str(quarantine.path),
            ) from exc
        raise _move_unconfirmed(quarantine) from exc


def _publish_move(
    source: _Entry,
    destination: _Entry,
    quarantine: _Entry,
    fd: int,
    expected: Stamp,
    record_capture: Callable[[Stamp], None],
) -> Stamp:
    source.check_parent()
    destination.check_parent()
    source.check_stamp(fd, expected)
    # Capture under a private name before trusting the result of a pathname rename.
    try:
        _rename(source, quarantine)
    except Problem as exc:
        if exc.reason == Reason.UNCERTAIN:
            raise _move_unconfirmed(quarantine) from exc
        raise

    try:
        captured_fd = os.open(
            quarantine.path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=quarantine.parent
        )
    except OSError as exc:
        raise _move_unconfirmed(quarantine) from exc
    try:
        if not os.path.samestat(os.fstat(captured_fd), os.fstat(fd)):
            _restore_move(source, quarantine, captured_fd)
            raise Problem(Reason.CHANGED, "Move source changed; captured entry restored")
        _sync_parents(source, quarantine)
        try:
            captured = _after_metadata_change(quarantine, fd, expected)
            source.check_parent()
            if not source.absent():
                raise Problem(Reason.CHANGED, "Move source name was reused")
            try:
                record_capture(captured)
            except Exception as exc:
                raise _move_unconfirmed(quarantine) from exc
            actual = _publish_rename(quarantine, destination, fd, captured)
        except Problem as exc:
            if exc.reason == Reason.UNCERTAIN:
                raise _move_unconfirmed(quarantine) from exc
            _restore_move(source, quarantine, captured_fd)
            raise
        try:
            source.check_parent()
            if not source.absent():
                raise Problem(Reason.CHANGED, "Move source name was reused")
        except (Problem, OSError) as exc:
            raise _move_unconfirmed(quarantine) from exc
    except OSError as exc:
        raise _move_unconfirmed(quarantine) from exc
    else:
        return actual
    finally:
        os.close(captured_fd)


def _record_publication(published: Callable[[Stamp], None], actual: Stamp) -> Stamp:
    try:
        published(actual)
    except Exception as exc:
        raise Problem(Reason.UNCERTAIN, "Import published but receipt unconfirmed") from exc
    return actual


def _copy_bytes(
    source_fd: int,
    partial_fd: int,
    size: int,
    cancelled: Callable[[], bool],
    progress: Callable[[int], None],
) -> None:
    copied = 0
    with os.fdopen(partial_fd, "wb", closefd=False) as output:
        while copied < size:
            _check_cancelled(cancelled)
            chunk = os.read(source_fd, min(size - copied, _CHUNK_BYTES))
            if not chunk:
                raise Problem(Reason.CHANGED, "Import source shortened")
            output.write(chunk)
            copied += len(chunk)
            progress(copied)
        _check_cancelled(cancelled)
        if os.read(source_fd, 1):
            raise Problem(Reason.CHANGED, "Import source grew")
    os.fsync(partial_fd)


def _copy(
    source: _Entry,
    destination: _Entry,
    source_fd: int,
    expected: Stamp,
    cancelled: Callable[[], bool],
    progress: Callable[[int], None],
    stage: Callable[[Stamp], None],
    published: Callable[[Stamp], None],
) -> Stamp:
    legacy = _Entry(staging_path(destination.path, "copy"), destination.parent)
    if not legacy.absent():
        raise Problem(Reason.UNCERTAIN, "Inspect retained import staging", str(legacy.path))
    # An interruption cannot strand a partial inode before evidence exists.
    try:
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=destination.parent)
    except OSError as exc:
        if exc.errno in (errno.EISDIR, errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise Problem(
                Reason.UNSUPPORTED, "Import copy requires anonymous file staging"
            ) from exc
        raise
    try:
        _copy_bytes(source_fd, fd, expected[2], cancelled, progress)
        _check_cancelled(cancelled)
        source.check_stamp(source_fd, expected)
        staged = _stamp(os.fstat(fd))
        if staged[2] != expected[2]:
            raise Problem(Reason.CHANGED, "Import staging entry has the wrong size")
        stage(staged)
        _check_cancelled(cancelled)
        source.check_parent()
        source.check_stamp(source_fd, expected)
        destination.check_parent()
        if not legacy.absent():
            raise Problem(Reason.UNCERTAIN, "Inspect retained import staging", str(legacy.path))
        if _stamp(os.fstat(fd)) != staged:
            raise Problem(Reason.CHANGED, "Import staging entry changed")
        _link_descriptor(fd, destination)
        with _after_effect():
            os.fsync(destination.parent)
            destination.check_parent()
            actual = _after_metadata_change(destination, fd, staged)
        return _record_publication(published, actual)
    finally:
        os.close(fd)


def _resume_move(
    source: _Entry,
    destination: _Entry,
    expected: Stamp,
    captured: Stamp,
    cancelled: Callable[[], bool],
    published: Callable[[Stamp], None],
) -> Stamp:
    quarantine = _Entry(staging_path(destination.path, "move"), destination.parent)
    try:
        with quarantine.open_source() as (fd, observed):
            source.check_parent()
            if observed != captured or captured[:4] != expected[:4] or not source.absent():
                raise Problem(Reason.CHANGED, "Move quarantine no longer matches its receipt")
            _check_cancelled(cancelled)
            _sync_parents(source, quarantine)
            actual = _publish_rename(quarantine, destination, fd, captured)
            with _after_effect():
                source.check_parent()
                if not source.absent():
                    raise Problem(Reason.CHANGED, "Move source name was reused")
            return _record_publication(published, actual)
    except (OSError, Problem) as exc:
        raise _move_unconfirmed(quarantine) from exc


def transfer(
    source: Path,
    destination: Path,
    expected: Stamp,
    mode: str,
    *,
    cancelled: Callable[[], bool],
    progress: Callable[[int], None],
    stage: Callable[[Stamp], None],
    published: Callable[[Stamp], None] = lambda _: None,
    record_capture: Callable[[Stamp], None] = lambda _: None,
    directory: tuple[int, int] | None = None,
    captured: Stamp | None = None,
) -> Stamp:
    """Record stage evidence before the effect and the exact receipt while the inode is open.

    The destination directory must be private. A symbolic link receipt identifies its source.
    """
    if mode not in ("move", "copy", "symlink", "hard-link"):
        raise Problem(Reason.INVALID, "Unknown local import mode")
    if captured is not None and (mode != "move" or directory is None):
        raise Problem(Reason.INVALID, "Captured move requires its pinned import directory")
    _check_path(source)
    _check_path(destination)
    _check_cancelled(cancelled)
    with (
        _preflight_errors(),
        _directory(source.parent) as source_parent,
        _directory(destination.parent) as destination_parent,
    ):
        origin, target = _Entry(source, source_parent), _Entry(destination, destination_parent)
        parent_info = os.fstat(destination_parent)
        if directory is not None and directory != (parent_info.st_dev, parent_info.st_ino):
            raise Problem(Reason.CHANGED, "Import directory changed before transfer")
        if captured is not None:
            return _resume_move(origin, target, expected, captured, cancelled, published)
        with origin.open_source() as (fd, observed):
            if observed != expected:
                raise Problem(Reason.CHANGED, "Import source changed")
            if not target.absent():
                raise Problem(Reason.CONFLICT, "Import destination already exists")
            if mode in ("move", "hard-link") and expected[0] != os.fstat(target.parent).st_dev:
                raise Problem(Reason.UNSUPPORTED, "Import mode requires the same filesystem")
            _check_cancelled(cancelled)
            if mode == "copy":
                return _copy(origin, target, fd, expected, cancelled, progress, stage, published)
            stage(expected)
            _check_cancelled(cancelled)
            if mode == "move":
                quarantine = _Entry(staging_path(destination, mode), target.parent)
                actual = _publish_move(origin, target, quarantine, fd, expected, record_capture)
            else:
                actual = _publish_link(origin, target, fd, expected, mode)
            return _record_publication(published, actual)
