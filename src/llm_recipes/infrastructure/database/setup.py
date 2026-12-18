"""First-run storage inspection and no-replace settings publication."""

import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from llm_recipes.application.contracts import (
    DataOrigin,
    StorageDecision,
    StorageHandoff,
    StorageLocation,
    StorageRecoveryReport,
    StorageRecoveryReview,
    StoreStatus,
)
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.infrastructure.paths import Roots, RootSelection, configured_data
from llm_recipes.infrastructure.rename import exclusive, exclusive_between

from . import Store, _create_parents, _errors, _identity

type SettingsAncestor = tuple[str, int, int]
type SettingsStamp = tuple[SettingsAncestor, tuple[int, ...] | None]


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
def _save_settings(
    store: Store,
    *,
    verify_registered: Callable[[], None] | None = None,
    reviewed: SettingsStamp | None = None,
) -> Iterator[None]:
    """Keep publication and cleanup failures distinct from a refused initialization."""
    registered = False
    try:
        with _stage_settings(store, before_publish=verify_registered, reviewed=reviewed):
            try:
                yield
            except Problem as error:
                registered = error.reason == Reason.UNCERTAIN
                raise
            registered = True
        if _check_settings(store):
            raise Problem(Reason.CHANGED, "Settings disappeared")
        if verify_registered is None:
            store.identity()
        else:
            verify_registered()
    except (OSError, Problem) as exc:
        if not registered or (isinstance(exc, Problem) and exc.reason == Reason.UNCERTAIN):
            raise
        raise Problem(
            Reason.UNCERTAIN,
            "Could not confirm registration and settings publication",
            remedy="Check settings.toml at the same path. Keep the state intact.",
        ) from exc


@contextmanager
def _stage_settings(
    store: Store,
    *,
    before_publish: Callable[[], None] | None,
    reviewed: SettingsStamp | None,
) -> Iterator[None]:
    """Prepare a private file and publish only to the verified directory."""
    config = store.roots.config
    settings = config / "settings.toml"
    if reviewed is not None and _settings_stamp(settings) != reviewed:
        raise Problem(Reason.CHANGED, "Configuration changed. Inspect storage again.")
    publish = _check_settings(store)
    if reviewed is not None and publish != (reviewed[1] is None):
        raise Problem(Reason.CHANGED, "Settings changed. Inspect storage again.")
    if not publish:
        yield
        if reviewed is not None and _settings_stamp(settings) != reviewed:
            raise Problem(Reason.CHANGED, "Configuration changed. Inspect storage again.")
    if reviewed is None:
        if publish:
            _create_parents(config)
            config.mkdir(mode=0o700, exist_ok=True)
        device, inode = _identity(config)
        ancestor = (str(config), device, inode)
    else:
        ancestor = reviewed[0]
    with _settings_directory(config, ancestor) as directory:
        if not publish:
            os.fsync(directory)
            return
        info = os.fstat(directory)
        expected = [info.st_dev, info.st_ino]
        name = f".settings-{uuid4().hex}"
        fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(f"data = {json.dumps(str(store.roots.data), ensure_ascii=False)}\n")
                output.flush()
                os.fsync(output.fileno())
            yield
            if before_publish is not None:
                before_publish()
            _require_settings_ancestor(ancestor)
            if _identity(config) != expected:
                raise Problem(Reason.CHANGED, "Configuration directory changed")
            exclusive(directory, name, "settings.toml")
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)


def _require_settings_ancestor(ancestor: SettingsAncestor) -> None:
    name, device, inode = ancestor
    try:
        current = _identity(Path(name))
    except FileNotFoundError as exc:
        raise Problem(Reason.CHANGED, "Configuration directory disappeared") from exc
    if current != [device, inode]:
        raise Problem(Reason.CHANGED, "Configuration directory changed")


@contextmanager
def _settings_directory(config: Path, ancestor: SettingsAncestor) -> Iterator[int]:
    """Use the reviewed directory, or create missing children below its open ancestor."""
    name, device, inode = ancestor
    path = Path(name)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path, flags)
    try:
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != (device, inode):
            raise Problem(Reason.CHANGED, "Configuration directory changed")
        _require_settings_ancestor(ancestor)
        for part in config.relative_to(path).parts:
            try:
                child = _install_settings_directory(directory, part, flags)
            except FileExistsError as exc:
                raise Problem(Reason.CHANGED, "Configuration directory appeared") from exc
            os.close(directory)
            directory = child
            path /= part
            info = os.fstat(directory)
            if _identity(path) != [info.st_dev, info.st_ino]:
                raise Problem(Reason.CHANGED, "Configuration directory changed")
        yield directory
    finally:
        os.close(directory)


def _install_settings_directory(parent: int, name: str, flags: int) -> int:
    """Return the open directory we created, not whatever occupies its final name."""
    temporary = f".config-{uuid4().hex}"
    os.mkdir(temporary, mode=0o700, dir_fd=parent)
    try:
        child = os.open(temporary, flags, dir_fd=parent)
        try:
            exclusive_between(parent, temporary, parent, name)
            os.fsync(parent)
        except BaseException:
            os.close(child)
            raise
        return child
    finally:
        with suppress(FileNotFoundError):
            os.rmdir(temporary, dir_fd=parent)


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
                with self.store._guard(False) as directory:
                    record = self.store._registration_record()
                    store_id = _verify_registered(self.store, record)
                    _complete_settings(self.store, directory, record)
                    return store_id
            selection = self.preview(self.store.roots.data)
        store = self._selected(selection.path)
        with _errors():
            current = self.preview(selection.path)
            if replace(current, available=selection.available) != selection:
                raise Problem(Reason.CHANGED, "Storage changed; check the location again")
            with _save_settings(store):
                return store.initialize(location=selection)


def _verify_registered(store: Store, record: dict[str, object]) -> str:
    if store._registration_record() != record:
        raise Problem(Reason.CHANGED, "Registration changed. Inspect storage again.")
    store_id = store._match_registration(record)
    store.require_accessible_roots()
    store._require_compatible_store(store_id)
    if store._registration_record() != record:
        raise Problem(Reason.CHANGED, "Registered storage changed during verification")
    store._match_registration(record)
    return store_id


def _complete_settings(
    store: Store,
    directory: int,
    record: dict[str, object],
    *,
    reviewed: SettingsStamp | None = None,
) -> None:
    """Publish without replacement under shared admission, including installed sessions."""

    def verify() -> None:
        _verify_registered(store, record)

    with _save_settings(store, verify_registered=verify, reviewed=reviewed):
        store._sync_registration(directory, record)


def _settings_stamp(settings: Path) -> SettingsStamp:
    for parent in settings.parents:
        try:
            device, inode = _identity(parent)
        except FileNotFoundError:
            continue
        break
    else:
        raise Problem(Reason.UNAVAILABLE, "Configuration directory unavailable")
    try:
        info = settings.lstat()
    except FileNotFoundError:
        file = None
    else:
        file = (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
    return (str(parent), device, inode), file


def _review_recovery(
    selection: RootSelection, store: Store, record: dict[str, object], proposed: Path | None
) -> tuple[StorageRecoveryReview, SettingsStamp]:
    roots = selection.roots
    if selection.problem is not None:
        raise selection.problem
    if replace(roots, data=store.roots.data) != store.roots:
        raise Problem(Reason.CHANGED, "Storage roots changed. Inspect storage again.")
    data = store.roots.data
    if proposed is not None and proposed != data:
        raise Problem(Reason.CHANGED, "The registered location is not the proposed location.")
    differs = roots.data != data
    if differs and selection.origin != DataOrigin.DEFAULT:
        raise Problem(
            Reason.CONFLICT, f"Correct the conflicting data path from {selection.origin}."
        )
    settings = roots.config / "settings.toml"
    stamp = _settings_stamp(settings)
    choices = []
    if (differs or proposed is not None) and stamp[1] is None:
        try:
            writable = os.access(stamp[0][0], os.W_OK | os.X_OK)
        except (OSError, ValueError) as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot check configuration permissions") from exc
        if writable:
            choices.append(StorageDecision.SAVE)
        elif not differs:
            raise Problem(Reason.DENIED, "Cannot save settings. Check configuration permissions.")
    if differs:
        choices.append(StorageDecision.SESSION)
    elif not choices:
        choices.append(StorageDecision.CONTINUE)
    revision = digest((record, selection.origin, str(roots.data), str(roots.cache), stamp))
    return StorageRecoveryReview(data, settings, proposed, revision, tuple(choices)), stamp


@dataclass(frozen=True)
class StorageRecovery:
    """Recover the registered store without claiming or changing storage roots."""

    argument: Path | None
    authority: Path

    def inspect(self, proposed: Path | None) -> StorageRecoveryReport:
        selection = Roots.inspect(self.argument)
        store = Store(selection.roots, self.authority)
        effective = store.compatibility(selection.origin, resolution_problem=selection.problem)
        paths = effective.storage_paths
        if (
            selection.problem is not None
            or paths is None
            or paths.registered_data is None
            or paths.registered_database != paths.effective_database
        ):
            return StorageRecoveryReport(effective)
        data = Path(paths.registered_data)
        candidate = replace(store, roots=replace(store.roots, data=data))
        registered = None if candidate == store else candidate.compatibility(DataOrigin.SESSION)
        evidence = (registered or effective).storage
        if evidence is None or evidence.status != StoreStatus.COMPATIBLE:
            return StorageRecoveryReport(effective, registered)
        try:
            with candidate._guard(False):
                record = candidate._registration_record()
                _verify_registered(candidate, record)
                review, _ = _review_recovery(selection, candidate, record, proposed)
        except Problem as error:
            return StorageRecoveryReport(effective, registered, blocker=error.detail)
        return StorageRecoveryReport(effective, registered, review)

    def resolve(self, review: StorageRecoveryReview, decision: StorageDecision) -> StorageHandoff:
        selection = Roots.inspect(self.argument)
        store = Store(replace(selection.roots, data=review.data), self.authority)
        with store._guard(False) as fd:
            # Re-read resolution and settings while holding authority admission.
            current = Roots.inspect(self.argument)
            record = store._registration_record()
            verified, stamp = _review_recovery(current, store, record, review.proposed)
            if verified != review or decision not in verified.decisions:
                raise Problem(Reason.CHANGED, "Storage or settings changed. Inspect storage again.")
            store_id = _verify_registered(store, record)
            if decision == StorageDecision.SAVE or (
                decision == StorageDecision.CONTINUE
                and review.proposed is not None
                and configured_data(store.roots.config) == store.roots.data
            ):
                _complete_settings(store, fd, record, reviewed=stamp)
            return StorageHandoff(
                store.roots.data, store_id, digest(record), decision == StorageDecision.SESSION
            )

    def verified_store(
        self, handoff: StorageHandoff, configured: Roots, origin: DataOrigin
    ) -> Store:
        selection = Roots.inspect(self.argument)
        if selection.problem is not None:
            raise selection.problem
        if selection.roots != configured or selection.origin != origin:
            raise Problem(Reason.CHANGED, "Data selection changed. Inspect storage again.")
        if handoff.session_only:
            allowed = (
                selection.origin == DataOrigin.DEFAULT and selection.roots.data != handoff.data
            )
        else:
            allowed = selection.roots.data == handoff.data
        if not allowed:
            raise Problem(Reason.CHANGED, "Data selection changed. Inspect storage again.")
        store = Store(replace(selection.roots, data=handoff.data), self.authority)
        with store._guard(False):
            record = store._registration_record()
            if (
                digest(record) != handoff.registration
                or _verify_registered(store, record) != handoff.store
            ):
                raise Problem(Reason.CHANGED, "Store changed. Inspect storage again.")
            if Roots.inspect(self.argument) != selection:
                raise Problem(Reason.CHANGED, "Data selection changed. Inspect storage again.")
        return store
