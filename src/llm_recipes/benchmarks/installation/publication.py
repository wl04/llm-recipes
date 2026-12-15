"""Intent-bound private staging and atomic Linux directory publication."""

import ctypes
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from llm_recipes.benchmarks.installation import files
from llm_recipes.domain.contracts import Problem, Reason, Step, digest

_RENAME_NOREPLACE = 1


def stage_path(data: Path, intent: str | None = None) -> Path:
    suffix = digest(intent) if intent is not None else "{intent_sha256}"
    return data / f".betterbench-{suffix}.stage"


def _changed() -> Problem:
    return Problem(Reason.CHANGED, "BetterBench staging authority changed")


def _present(fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def _opened(path: Path, expected: os.stat_result) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(expected, os.fstat(fd)):
            raise _changed()
        yield fd
    finally:
        os.close(fd)


@dataclass(slots=True)
class Publication:
    destination: Path
    authority: os.stat_result
    step: Step
    intent: str
    recorded: str | None = None
    _created: os.stat_result | None = field(default=None, init=False)

    @property
    def stage(self) -> Path:
        return stage_path(self.destination.parent, self.intent)

    @property
    def _marker(self) -> Path:
        return self.stage.with_suffix(".intent")

    def _proof(self, info: os.stat_result) -> bytes:
        return digest((asdict(self.step), self.intent, info.st_dev, info.st_ino)).encode()

    def _require_data(self) -> None:
        data = files.directory(self.destination.parent, private=True)
        if not os.path.samestat(data, self.authority):
            raise _changed()

    def require_fresh(self) -> None:
        self._require_data()
        paths = (self.stage, self._marker, self.destination)
        with _opened(self.destination.parent, self.authority) as fd:
            if any(_present(fd, path.name) for path in paths):
                raise _changed()

    def create(self) -> str:
        self.require_fresh()
        with _opened(self.destination.parent, self.authority) as fd:
            os.mkdir(self.stage.name, mode=0o700, dir_fd=fd)
            self._created = os.stat(self.stage.name, dir_fd=fd, follow_symlinks=False)
            self._require_data()
            if not os.path.samestat(self._created, files.directory(self.stage, private=True)):
                raise _changed()
            files.create(self.destination.parent, self._marker.name, self._proof(self._created))
            os.fsync(fd)
        return self._proof(self.require_stage()).decode()

    def require_destination(self) -> None:
        self._require_data()
        info = files.directory(self.destination, private=True)
        if self.recorded != self._proof(info).decode() or files.read(
            self._marker, 64
        ) != self._proof(info):
            raise _changed()

    def require_stage(self) -> os.stat_result:
        self._require_data()
        info = files.directory(self.stage, private=True)
        if (
            info.st_dev != self.authority.st_dev
            or (self._created is not None and not os.path.samestat(self._created, info))
            or (self.recorded is not None and self.recorded != self._proof(info).decode())
            or files.read(self._marker, 64) != self._proof(info)
        ):
            raise _changed()
        return info

    def unpublished(self) -> bool:
        """A missing stage with a surviving marker can mean a lost publication."""
        self._require_data()
        with _opened(self.destination.parent, self.authority) as fd:
            if _present(fd, self.destination.name):
                return False
            if (
                self._created is not None
                or self.recorded is not None
                or _present(fd, self.stage.name)
                or _present(fd, self._marker.name)
            ):
                self.require_stage()
            self._require_data()
            return not _present(fd, self.destination.name)

    def publish(self, check_cancelled: Callable[[], None]) -> None:
        try:
            rename = ctypes.CDLL(None, use_errno=True).renameat2
        except AttributeError as error:
            raise Problem(Reason.UNSUPPORTED, "Atomic publication is unavailable") from error
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        source, target = os.fsencode(self.stage.name), os.fsencode(self.destination.name)
        with _opened(self.destination.parent, self.authority) as fd:
            info = self.require_stage()
            with _opened(self.stage, info) as staged:
                os.fsync(staged)
            check_cancelled()
            self.require_stage()
            if rename(fd, source, fd, target, _RENAME_NOREPLACE) != 0:
                raise OSError(ctypes.get_errno(), "Cannot publish BetterBench installation")
            os.fsync(fd)
        self._require_data()
        if not os.path.samestat(info, files.directory(self.destination, private=True)):
            raise _changed()
