"""Keep terminal submission handles under the registered authority, outside Job history."""

import fcntl
import math
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass

from llm_recipes.application.jobs.recovery import (
    Attempt,
    AttemptGone,
    Intent,
    WrongStore,
    intent_key,
)
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document

from . import Store

_DIRECTORY = "submissions"
_TEMP = "publish.tmp"
_LIMIT = 64
_RECORD_BYTES = 2048
_FIELDS = {"schema", "store", "scope", "submission_id", "digest", "operation", "started_at"}


def _private(fd: int, *, directory: bool = False) -> None:
    info = os.fstat(fd)
    if (
        info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or (not stat.S_ISDIR(info.st_mode) if directory else not stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise Problem(Reason.CHANGED, "Unsafe submission journal identity or permissions")


def _decode(raw: bytes, scope: str) -> Attempt:
    fields = document(raw, limit=_RECORD_BYTES)
    if fields.keys() != _FIELDS or type(fields["schema"]) is not int or fields["schema"] != 1:
        raise Problem(Reason.UNCERTAIN, "Unrecognized submission journal record")
    store, key, digest, operation, started = (
        fields["store"],
        fields["submission_id"],
        fields["digest"],
        fields["operation"],
        fields["started_at"],
    )
    if (
        fields["scope"] != scope
        or not isinstance(store, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", store)
        or not isinstance(key, str)
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or not isinstance(operation, str)
        or not re.fullmatch(r"[a-z0-9_.-]{1,64}", operation)
        or not isinstance(started, (int, float))
        or isinstance(started, bool)
        or not 0 < started < 253402214400
        or not math.isfinite(started)
    ):
        raise Problem(Reason.UNCERTAIN, "Invalid submission journal record")
    return Attempt(store, scope, key, digest, operation, float(started))


def _filename(scope: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{64}", scope):
        raise Problem(Reason.INVALID, "Invalid submission journal scope")
    return f"{scope}.json"


def _names(directory: int) -> Iterator[str]:
    with os.scandir(directory) as records:
        for record in records:
            if re.fullmatch(r"[a-f0-9]{64}\.json", record.name):
                yield record.name


def _lock(fd: int, operation: int) -> bool:
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class AttemptJournal:
    store: Store

    @contextmanager
    def _directory(self, store: str, *, create: bool = False) -> Iterator[int | None]:
        with self.store.registered_authority() as (root, actual):
            if actual != store:
                raise WrongStore()
            if create:
                try:
                    with suppress(FileExistsError):
                        os.mkdir(_DIRECTORY, 0o700, dir_fd=root)
                    os.fsync(root)
                except OSError as error:
                    raise Problem(
                        Reason.UNAVAILABLE, "Unable to open submission journal"
                    ) from error
            try:
                fd = os.open(_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            except FileNotFoundError:
                yield None
                return
            try:
                _private(fd, directory=True)
                yield fd
            finally:
                os.close(fd)

    @staticmethod
    @contextmanager
    def _record(directory: int, scope: str) -> Iterator[tuple[int, Attempt] | None]:
        try:
            fd = os.open(
                _filename(scope), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        except FileNotFoundError:
            yield None
            return
        with os.fdopen(fd, "rb") as stream:
            _private(fd)
            yield fd, _decode(stream.read(_RECORD_BYTES + 1), scope)

    @staticmethod
    @contextmanager
    def _publish(directory: int, attempt: Attempt) -> Iterator[None]:
        count = sum(1 for _ in _names(directory))
        if count >= _LIMIT:
            raise Problem(Reason.BLOCKED, "Check outstanding submissions in Jobs before approving")
        raw = canonical({"schema": 1, **asdict(attempt)}).encode()
        if _decode(raw, attempt.scope) != attempt:
            raise Problem(Reason.INVALID, "Submission handle cannot be saved")
        try:
            with suppress(FileNotFoundError):
                os.unlink(_TEMP, dir_fd=directory)
            fd = os.open(_TEMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Unable to stage submission handle") from error
        with os.fdopen(fd, "wb") as stream:
            if not _lock(fd, fcntl.LOCK_EX):
                raise Problem(Reason.BLOCKED, "Submission journal is busy")
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
            try:
                os.rename(
                    _TEMP, _filename(attempt.scope), src_dir_fd=directory, dst_dir_fd=directory
                )
                os.fsync(directory)
            except OSError as error:
                raise Problem(Reason.UNAVAILABLE, "Unable to save submission handle") from error
            yield

    def entries(self, store: str) -> tuple[Attempt, ...]:
        with self._directory(store) as directory:
            if directory is None:
                return ()
            if not _lock(directory, fcntl.LOCK_SH):
                raise Problem(Reason.BLOCKED, "Submission journal is busy")
            found: list[Attempt] = []
            for name in _names(directory):
                if len(found) >= _LIMIT:
                    raise Problem(Reason.UNCERTAIN, "Too many submission journal records")
                with self._record(directory, name.removesuffix(".json")) as record:
                    if record is None:
                        raise Problem(Reason.CHANGED, "Submission journal changed")
                    if record[1].store != store:
                        raise WrongStore()
                    found.append(record[1])
            return tuple(
                sorted(found, key=lambda item: (item.started_at, item.scope), reverse=True)
            )

    def find(self, intent: Intent) -> Attempt | None:
        with self._directory(intent[0]) as directory:
            if directory is None:
                return None
            with self._record(directory, intent_key(intent)) as record:
                attempt = record[1] if record else None
                if attempt and attempt.store != intent[0]:
                    raise WrongStore()
                return attempt

    @contextmanager
    def sending(self, attempt: Attempt, *, repeat: bool) -> Iterator[None]:
        with self._directory(attempt.store, create=True) as directory, ExitStack() as claim:
            if directory is None or not _lock(directory, fcntl.LOCK_EX):
                raise Problem(Reason.BLOCKED, "Submission journal is busy")
            try:
                current = claim.enter_context(self._record(directory, attempt.scope))
                if not repeat:
                    if current is not None:
                        raise Problem(Reason.CONFLICT, "Check the original submission in Jobs")
                    claim.enter_context(self._publish(directory, attempt))
                elif current is None or current[1] != attempt:
                    raise AttemptGone()
                elif not _lock(current[0], fcntl.LOCK_EX):
                    raise Problem(Reason.BLOCKED, "Original submission is busy; check again")
            finally:
                fcntl.flock(directory, fcntl.LOCK_UN)
            # Keep only the per-attempt lock while calling admission.
            yield

    @contextmanager
    def idle(self, attempt: Attempt) -> Iterator[bool]:
        with self._directory(attempt.store) as directory, ExitStack() as claim:
            if directory is None or not _lock(directory, fcntl.LOCK_SH):
                raise Problem(Reason.CHANGED, "Submission journal unavailable or changed")
            try:
                current = claim.enter_context(self._record(directory, attempt.scope))
                if current is None or current[1] != attempt:
                    raise AttemptGone()
                idle = _lock(current[0], fcntl.LOCK_SH)
            finally:
                fcntl.flock(directory, fcntl.LOCK_UN)
            yield idle

    def remove(self, attempt: Attempt, verify: Callable[[], bool]) -> None:
        with self._directory(attempt.store) as directory:
            if directory is None:
                raise Problem(Reason.UNAVAILABLE, "Submission journal unavailable")
            if not _lock(directory, fcntl.LOCK_EX):
                raise Problem(Reason.BLOCKED, "Submission journal is busy")
            with self._record(directory, attempt.scope) as current:
                if current is None or current[1] != attempt:
                    raise AttemptGone()
                if not _lock(current[0], fcntl.LOCK_EX) or not verify():
                    raise Problem(Reason.UNCERTAIN, "Check submission before dismissing")
                try:
                    os.unlink(_filename(attempt.scope), dir_fd=directory)
                    os.fsync(directory)
                except OSError as error:
                    raise Problem(Reason.UNAVAILABLE, "Unable to dismiss submission") from error
