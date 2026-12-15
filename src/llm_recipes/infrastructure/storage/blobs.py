"""Resumable content-addressed staging and no-replace publication on one filesystem."""

import errno
import fcntl
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from llm_recipes.application.models import ModelFile
from llm_recipes.application.models.local import validate_local
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.downloads import Response

type Fetch = Callable[[PinnedFile, int], AbstractContextManager[Response]]
type Blob = PinnedFile | ModelFile
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
_STAGE = "user.llm-recipes.stage"


def require_external(fd: int) -> None:
    """Managed stages retain their marker after publication and are never external inputs."""
    try:
        os.getxattr(fd, _STAGE)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
    else:
        raise Problem(Reason.BLOCKED, "Managed download cannot be registered as an external file")


def _regular(fd: int, path: Path) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o022
        or not os.path.samestat(info, path.lstat())
    ):
        raise Problem(Reason.CHANGED, "Unsafe file in managed storage")
    return info


def _check_source(file: ModelFile, fd: int | None = None) -> None:
    path = Path(file.path)
    try:
        entry = path.lstat()
        info = os.fstat(fd) if fd is not None else entry
        if (
            not stat.S_ISREG(info.st_mode)
            or (info.st_dev, info.st_ino) != (file.device, file.inode)
            or info.st_ctime_ns != file.changed_ns
            or info.st_size != file.size
            or not os.path.samestat(info, entry)
            or path.resolve(strict=True) != path
        ):
            raise Problem(Reason.CHANGED, "Local copy source changed", file.name)
        if fd is not None:
            require_external(fd)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Local copy source missing", file.name) from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Local copy source inaccessible", file.name) from exc


def _copy_bytes(
    file: ModelFile,
    source: BinaryIO,
    destination: BinaryIO | None,
    cancelled: Callable[[], bool],
) -> None:
    checksum = hashlib.sha256()
    remaining = file.size
    while remaining:
        if cancelled():
            raise Problem(Reason.BLOCKED, "Copy cancelled", file.name)
        chunk = source.read(min(1 << 20, remaining))
        if not chunk:
            raise Problem(Reason.CHANGED, "Local copy source shortened", file.name)
        checksum.update(chunk)
        remaining -= len(chunk)
        if destination is not None:
            destination.write(chunk)
    if source.read(1) or checksum.hexdigest() != file.sha256:
        raise Problem(Reason.CHANGED, "Local copy source checksum changed", file.name)
    _check_source(file, source.fileno())


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except BlockingIOError as exc:
        raise Problem(Reason.BLOCKED, "Artifact has an active writer") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Artifact storage unavailable") from exc


@dataclass(frozen=True)
class Blobs:
    root: Path
    identity: Callable[[], str]
    store: str
    fetch: Fetch

    @property
    def directory(self) -> Path:
        return self.root / "blobs"

    def _check(self, fd: int | None = None) -> None:
        if self.identity() != self.store or self.directory.resolve() != self.directory:
            raise Problem(Reason.CHANGED, "Artifact store changed")
        if fd is not None:
            info = os.fstat(fd)
            if (
                not os.path.samestat(info, self.directory.lstat())
                or info.st_uid != os.getuid()
                or info.st_mode & 0o022
                or info.st_dev != self.root.stat().st_dev
            ):
                raise Problem(Reason.CHANGED, "Artifact directory changed")

    def _marker(self, file: Blob, info: os.stat_result) -> bytes:
        return canonical((self.store, file.sha256, file.size, info.st_dev, info.st_ino)).encode()

    def _require_marker(self, fd: int, file: Blob, info: os.stat_result) -> None:
        try:
            marker = os.getxattr(fd, _STAGE)
        except OSError as exc:
            if exc.errno != errno.ENODATA:
                raise
            raise Problem(Reason.CHANGED, "No staging receipt; inspect storage", file.name) from exc
        if marker != self._marker(file, info):
            raise Problem(Reason.CHANGED, "Staging receipt does not match file", file.name)

    def require_owned(self, file: ModelFile) -> None:
        validate_local(file)
        path = self.directory / file.sha256
        with _storage_errors():
            self._check()
            with os.fdopen(os.open(path, _FLAGS | os.O_RDONLY), "rb") as stream:
                fd = stream.fileno()
                stamp = _regular(fd, path)
                self._require_marker(fd, file, stamp)
                if (
                    str(path) != file.path
                    or (stamp.st_dev, stamp.st_ino) != (file.device, file.inode)
                    or stamp.st_ctime_ns != file.changed_ns
                    or stamp.st_size != file.size
                    or hashlib.file_digest(stream, "sha256").hexdigest() != file.sha256
                    or _regular(fd, path).st_ctime_ns != file.changed_ns
                ):
                    raise Problem(Reason.CHANGED, "Managed blob identity changed", file.sha256)

    def partial_size(self, file: PinnedFile) -> int:
        """Count only bytes eligible for a checked resume, not verified content."""
        name = file.sha256 + ".part"
        path = self.directory / name
        with _storage_errors():
            self._check()
            try:
                directory = os.open(self.directory, os.O_DIRECTORY | _FLAGS)
            except FileNotFoundError:
                return 0
            try:
                self._check(directory)
                try:
                    fd = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=directory)
                except FileNotFoundError:
                    return 0
                with os.fdopen(fd, "rb"):
                    stamp = _regular(fd, path)
                    self._require_marker(fd, file, stamp)
                    if (
                        stamp.st_size > file.size
                        or _regular(fd, path).st_ctime_ns != stamp.st_ctime_ns
                    ):
                        raise Problem(Reason.CHANGED, "Inspect partial content", file.name)
                    self._check(directory)
                    return stamp.st_size
            finally:
                os.close(directory)

    def available(self, file: Blob) -> bool:
        if isinstance(file, ModelFile):
            validate_local(file)
        path = self.directory / file.sha256
        with _storage_errors():
            self._check()
            try:
                directory = os.open(self.directory, os.O_DIRECTORY | _FLAGS)
            except FileNotFoundError:
                return False
            try:
                self._check(directory)
                try:
                    fd = os.open(file.sha256, os.O_RDONLY | _FLAGS, dir_fd=directory)
                except FileNotFoundError:
                    return False
                with os.fdopen(fd, "rb") as stream:
                    before = _regular(fd, path)
                    if isinstance(file, ModelFile) and (before.st_dev, before.st_ino) == (
                        file.device,
                        file.inode,
                    ):
                        raise Problem(Reason.CHANGED, "Source aliases managed storage", file.name)
                    if (
                        before.st_size != file.size
                        or hashlib.file_digest(stream, "sha256").hexdigest() != file.sha256
                        or _regular(fd, path).st_ctime_ns != before.st_ctime_ns
                    ):
                        raise Problem(Reason.CHANGED, "Cached content changed", file.name)
                self._check(directory)
            finally:
                os.close(directory)
            return True

    def acquire(
        self,
        file: PinnedFile,
        *,
        offline: bool = False,
        cancelled: Callable[[], bool] = lambda: False,
        staging: Callable[[int, int], None] | None = None,
    ) -> Path:
        path = self.directory / file.sha256
        if self.available(file):
            return path
        if offline:
            raise Problem(Reason.BLOCKED, "Missing offline artifact", file.name)
        with self._writer(file) as directory:
            if not self.available(file):
                self._publish(directory, file, cancelled, staging)
        if not self.available(file):
            raise Problem(Reason.UNCERTAIN, "Published file unavailable", file.name)
        return path

    def copy(
        self,
        file: ModelFile,
        *,
        cancelled: Callable[[], bool],
        staging: Callable[[int, int], None],
    ) -> Path:
        """Verify the reviewed external inode even when another writer wins publication."""
        validate_local(file)
        with _storage_errors():
            self._check()
            _check_source(file)
            fd = os.open(file.path, os.O_RDONLY | _FLAGS)
            with os.fdopen(fd, "rb") as source:
                _check_source(file, fd)
                with self._writer(file) as directory:
                    if self.available(file):
                        _copy_bytes(file, source, None, cancelled)
                    else:
                        self._publish(directory, file, cancelled, staging, source=source)
        if not self.available(file):
            raise Problem(Reason.UNCERTAIN, "Published file unavailable", file.name)
        return self.directory / file.sha256

    @contextmanager
    def _writer(self, file: Blob) -> Iterator[int]:
        if isinstance(file, ModelFile):
            validate_local(file)
        with _storage_errors():
            self._check()
            self.directory.mkdir(mode=0o700, exist_ok=True)
            directory = os.open(self.directory, os.O_DIRECTORY | _FLAGS)
            try:
                self._check(directory)
                lock = os.open(
                    file.sha256 + ".lock", os.O_CREAT | os.O_RDWR | _FLAGS, 0o600, dir_fd=directory
                )
                try:
                    _regular(lock, self.directory / (file.sha256 + ".lock"))
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    yield directory
                finally:
                    os.close(lock)
            finally:
                os.close(directory)

    def inspect(
        self, file: Blob, expected: tuple[int, int] | None, *, reconcile: bool
    ) -> ModelFile:
        if isinstance(file, ModelFile):
            validate_local(file)
        path = self.directory / file.sha256
        with _storage_errors():
            self._check()
            try:
                info = path.lstat()
            except FileNotFoundError as exc:
                if not self.available(file):
                    raise Problem(Reason.MISSING, "Artifact not published") from exc
                raise Problem(Reason.CHANGED, "Publication changed") from exc
            if reconcile and expected is not None:
                if (info.st_dev, info.st_ino) != expected:
                    raise Problem(Reason.CHANGED, "Published inode does not match staging")
                if info.st_nlink == 2:
                    self.recover(file, expected)
                    info = path.lstat()
            if expected == (info.st_dev, info.st_ino):
                with os.fdopen(os.open(path, _FLAGS | os.O_RDONLY), "rb") as published:
                    self._require_marker(published.fileno(), file, info)
            if not self.available(file) or path.lstat().st_ctime_ns != info.st_ctime_ns:
                raise Problem(Reason.CHANGED, "Publication changed during inspection")
            return ModelFile(
                file.name,
                str(path),
                file.sha256,
                file.size,
                info.st_dev,
                info.st_ino,
                changed_ns=info.st_ctime_ns,
            )

    def recover(self, file: Blob, expected: tuple[int, int] | None = None) -> None:
        """Complete the link-to-unlink gap only for two names of the verified inode."""
        partial = file.sha256 + ".part"
        with self._writer(file) as directory:
            fd = os.open(file.sha256, _FLAGS | os.O_RDONLY, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(fd)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or (expected is not None and expected != (before.st_dev, before.st_ino))
                    or before.st_nlink != 2
                    or before.st_uid != os.getuid()
                    or before.st_mode & 0o022
                    or before.st_size != file.size
                    or hashlib.file_digest(stream, "sha256").hexdigest() != file.sha256
                ):
                    raise Problem(Reason.CHANGED, "Unproven published content")
                self._require_marker(fd, file, before)
                self._check(directory)
                try:
                    for name in (partial, file.sha256):
                        entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if (
                            not os.path.samestat(before, entry)
                            or before.st_ctime_ns != entry.st_ctime_ns
                        ):
                            raise Problem(Reason.CHANGED, "Published links changed")
                    os.unlink(partial, dir_fd=directory)
                    os.fsync(directory)
                except OSError as exc:
                    raise Problem(Reason.UNCERTAIN, "Check published links") from exc

    def _publish(
        self,
        directory: int,
        file: Blob,
        cancelled: Callable[[], bool],
        staging: Callable[[int, int], None] | None,
        *,
        source: BinaryIO | None = None,
    ) -> None:
        partial = file.sha256 + ".part"
        path = self.directory / partial
        try:
            fd = os.open(
                partial, os.O_RDWR | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory
            )
            created = True
        except FileExistsError:
            fd = os.open(partial, os.O_RDWR | _FLAGS, dir_fd=directory)
            created = False
        with os.fdopen(fd, "r+b") as stream:
            info = _regular(fd, path)
            if created:
                os.setxattr(fd, _STAGE, self._marker(file, info), os.XATTR_CREATE)
                os.fsync(fd)
                os.fsync(directory)
            self._require_marker(fd, file, info)
            if isinstance(file, ModelFile):
                if source is None or info.st_size > file.size:
                    raise Problem(Reason.CHANGED, "Invalid local staging input", file.name)
                _copy_bytes(file, source, stream, cancelled)
            else:
                self._transfer(stream, file, cancelled)
            stream.flush()
            stream.seek(0)
            before = _regular(fd, path)
            if (
                before.st_size != file.size
                or hashlib.file_digest(stream, "sha256").hexdigest() != file.sha256
            ):
                self._check(directory)
                _regular(fd, path)
                self._require_marker(fd, file, before)
                stream.truncate(0)
                raise Problem(Reason.FAILED, "Artifact checksum mismatch", file.name)
            os.fsync(fd)
            self._check(directory)
            if staging:
                staging(before.st_dev, before.st_ino)
                self._check(directory)
            self._require_marker(fd, file, before)
            if _regular(fd, path).st_ctime_ns != before.st_ctime_ns or cancelled():
                raise Problem(Reason.UNCERTAIN, "Staging interrupted", file.name)
            if isinstance(file, ModelFile):
                _check_source(file, source.fileno() if source is not None else None)
            try:
                os.link(
                    partial,
                    file.sha256,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
            except FileExistsError:
                return
            try:
                os.fsync(directory)
                if not os.path.samestat(os.fstat(fd), path.lstat()):
                    raise Problem(Reason.UNCERTAIN, "Partial file changed during publication")
                os.unlink(partial, dir_fd=directory)
                os.fsync(directory)
            except OSError as exc:
                raise Problem(
                    Reason.UNCERTAIN, "Check publication before retry", file.name
                ) from exc

    def _transfer(self, stream: BinaryIO, file: PinnedFile, cancelled: Callable[[], bool]) -> None:
        offset = stream.seek(0, os.SEEK_END)
        if offset > file.size:
            raise Problem(Reason.CHANGED, "Partial content exceeds approved size", file.name)
        if offset == file.size:
            return
        if cancelled():
            raise Problem(Reason.BLOCKED, "Transfer cancelled", file.name)
        with self.fetch(file, offset) as response:
            response.require(file, offset)
            while True:
                if cancelled():
                    raise Problem(Reason.BLOCKED, "Transfer cancelled", file.name)
                chunk = response.body.read(min(1 << 20, file.size - offset + 1))
                if not chunk:
                    break
                offset += len(chunk)
                if offset > file.size:
                    raise Problem(Reason.FAILED, "Download exceeded approved size", file.name)
                stream.write(chunk)
        if offset != file.size:
            raise Problem(Reason.FAILED, "Incomplete download", file.name, "Review retry")
