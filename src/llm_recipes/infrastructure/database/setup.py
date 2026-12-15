"""First-run storage inspection and no-replace settings publication."""

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from llm_recipes.application.contracts import StorageLocation
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.paths import configured_data
from llm_recipes.infrastructure.rename import exclusive

from . import Store, _create_parents, _errors, _identity


def _filesystem(device: int) -> str | None:
    """Mount labels are optional. Never expose a mount source or options."""
    number = f"{os.major(device)}:{os.minor(device)}".encode()
    try:
        with open("/proc/self/mountinfo", "rb") as mounts:
            for line in mounts:
                fields = line.split(maxsplit=3)
                if len(fields) == 4 and fields[2] == number:
                    label = fields[3].partition(b" - ")[2].partition(b" ")[0]
                    if re.fullmatch(rb"[A-Za-z0-9_.-]{1,48}", label):
                        return label.decode("ascii")
    except OSError:
        return None
    return None


def _directory(path: Path) -> tuple[Path, os.stat_result]:
    while True:
        try:
            info = path.lstat()
        except FileNotFoundError:
            path = path.parent
            continue
        try:
            writable = os.access(path, os.W_OK | os.X_OK)
        except (OSError, ValueError) as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect directory permissions") from exc
        if not stat.S_ISDIR(info.st_mode) or not writable:
            raise Problem(Reason.DENIED, "Choose a writable physical directory")
        return path, info


def _check_settings(store: Store) -> bool:
    """Return whether publication is needed. Never replace user configuration."""
    roots = store.roots
    override = os.environ.get("LLM_RECIPES_DATA")
    if override is not None and Path(override) != roots.data:
        raise Problem(Reason.CONFLICT, "Unset LLM_RECIPES_DATA before choosing another location")
    configured = configured_data(roots.config)
    if configured == roots.data:
        return False
    if configured is not None or (roots.config / "settings.toml").exists():
        raise Problem(Reason.CONFLICT, "Check the existing data setting in settings.toml first")
    return True


@contextmanager
def _save_settings(store: Store) -> Iterator[None]:
    """Keep publication and cleanup failures distinct from a refused initialization."""
    registered = False
    try:
        with _stage_settings(store):
            try:
                yield
            except Problem as error:
                registered = error.reason == Reason.UNCERTAIN
                raise
            registered = True
        if _check_settings(store):
            raise Problem(Reason.CHANGED, "Settings disappeared")
        store.identity()
    except (OSError, Problem) as exc:
        if not registered or (isinstance(exc, Problem) and exc.reason == Reason.UNCERTAIN):
            raise
        raise Problem(
            Reason.UNCERTAIN,
            "Could not confirm registration and settings publication",
            remedy="Check settings.toml and retry init --data with the same path",
        ) from exc


@contextmanager
def _stage_settings(store: Store) -> Iterator[None]:
    """Prepare a private file before claiming the store; publish only on success."""
    if not _check_settings(store):
        yield
        directory = os.open(store.roots.config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return
    config = store.roots.config
    _create_parents(config)
    config.mkdir(mode=0o700, exist_ok=True)
    expected = _identity(config)
    directory = os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if [info.st_dev, info.st_ino] != expected:
            raise Problem(Reason.CHANGED, "Configuration directory changed")
        name = f".settings-{uuid4().hex}"
        fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(f"data = {json.dumps(str(store.roots.data), ensure_ascii=False)}\n")
                output.flush()
                os.fsync(output.fileno())
            yield
            if _identity(config) != expected:
                raise Problem(Reason.CHANGED, "Configuration directory changed")
            exclusive(directory, name, "settings.toml")
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
    finally:
        os.close(directory)


@dataclass(frozen=True)
class StorageSetup:
    store: Store

    def _selected(self, path: Path) -> Store:
        return replace(self.store, roots=replace(self.store.roots, data=path))

    def preview(self, path: Path) -> StorageLocation:
        """Inspect the chosen filesystem without creating directories or opening a database."""
        if not path.is_absolute() or ".." in path.parts or not str(path).isprintable():
            raise Problem(Reason.INVALID, "Enter a printable absolute directory without '..'")
        store = self._selected(path)
        store.require_empty()
        with _errors():
            _check_settings(store)
            _directory(store.roots.state)
            ancestor, info = _directory(path)
            usage = os.statvfs(ancestor)
            return StorageLocation(
                path,
                usage.f_bavail * usage.f_frsize,
                _filesystem(info.st_dev),
                ancestor,
                info.st_dev,
                info.st_ino,
            )

    def initialize(self, selection: StorageLocation | None = None) -> str:
        """Recheck a terminal selection or initialize a CLI-selected path idempotently."""
        if selection is None:
            if self.store.authority.exists():
                # A failed settings publication can be retried only for the exact live store.
                store_id = self.store.identity()
                with _errors(), _save_settings(self.store):
                    self.store.sync_registration(store_id)
                return store_id
            selection = self.preview(self.store.roots.data)
        store = self._selected(selection.path)
        with _errors():
            current = self.preview(selection.path)
            if replace(current, available=selection.available) != selection:
                raise Problem(Reason.CHANGED, "Storage changed; check the location again")
            with _save_settings(store):
                return store.initialize(location=selection)
