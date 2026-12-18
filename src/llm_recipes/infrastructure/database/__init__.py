"""One workstation authority. Every operation reopens and checks its registered store."""

import fcntl
import os
import pwd
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from itertools import combinations
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from llm_recipes.application.contracts import (
    DataOrigin,
    Finding,
    RegistrationStatus,
    StorageLocation,
    StoragePaths,
    StoreEvidence,
    StoreStatus,
)
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.paths import Roots

from .reservations import require_available
from .schema import MAX_SCHEMA, MIN_SCHEMA, StoreRefusal, initialize_schema, validate_schema


def host_authority() -> Path:
    """Do not let HOME, XDG or a launch option select a second authority."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".llm-recipes-authority"


def _create_parents(root: Path) -> None:
    missing = []
    for parent in root.parents:
        if parent.exists():
            break
        missing.append(parent)
    for parent in reversed(missing):
        parent.mkdir(mode=0o700)


def _identity(path: Path, *, directory: bool = True) -> list[int]:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not valid
        or path.resolve(strict=True) != path
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
        or (not directory and info.st_nlink != 1)
    ):
        raise Problem(Reason.CHANGED, "Unsafe resource identity or permissions")
    return [info.st_dev, info.st_ino]


class RegistrationRefusal(Problem):
    def __init__(self, status: RegistrationStatus, detail: str) -> None:
        super().__init__(
            Reason.UNAVAILABLE,
            detail,
            remedy="Keep the state intact. Restore access to the registered storage and recheck.",
        )
        self.status = status


def _read_registration(stream: BinaryIO) -> dict[str, object]:
    try:
        record = document(stream.read(8193), limit=8192)
        fields = {"store", "database", "data_path", "file", "state", "data", "authority"}
        if record.keys() != fields:
            raise ValueError("Invalid registration fields")
        store = record.get("store")
        if not isinstance(store, str) or not store:
            raise ValueError("Missing or invalid store identity")
        for key in ("database", "data_path"):
            path = record.get(key)
            if (
                not isinstance(path, str)
                or "\0" in path
                or not Path(path).is_absolute()
                or ".." in Path(path).parts
            ):
                raise ValueError(f"Invalid {key}")
        for key in ("file", "state", "data", "authority"):
            identity = record.get(key)
            if (
                not isinstance(identity, list)
                or len(identity) != 2
                or not all(type(number) is int for number in identity)
            ):
                raise ValueError(f"Missing or invalid {key}")
    except (Problem, ValueError) as exc:
        raise RegistrationRefusal(
            RegistrationStatus.MALFORMED, "Authority registration is incomplete or malformed"
        ) from exc
    return record


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.IntegrityError):
            raise Problem(Reason.CONFLICT, "Conflicting resource or reference") from exc
        if getattr(exc, "sqlite_errorcode", 0) == sqlite3.SQLITE_READONLY_ROLLBACK:
            raise StoreRefusal(
                StoreStatus.INTERRUPTED,
                Reason.UNCERTAIN,
                "An interrupted database operation prevents read-only validation",
                "No recovery was attempted. Keep the database and journal together for inspection.",
            ) from exc
        if isinstance(exc, BlockingIOError) or getattr(exc, "sqlite_errorcode", 0) & 255 in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise Problem(Reason.BLOCKED, "Store busy", remedy="Inspect active operations") from exc
        raise Problem(Reason.UNAVAILABLE, "Cannot access launcher state") from exc


@contextmanager
def _atomic(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        try:
            db.execute("COMMIT")
        except sqlite3.Error as exc:
            raise Problem(Reason.UNCERTAIN, "Check durable state before resubmitting") from exc
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")


@contextmanager
def _initialization(*, persistent: bool) -> Iterator[None]:
    """After claiming the authority, an error is not permission to select a new path."""
    try:
        yield
    except (Problem, OSError, sqlite3.Error) as exc:
        if not persistent:
            raise
        raise Problem(
            Reason.UNCERTAIN,
            "Storage initialization may be incomplete",
            remedy="Check registration and settings at the same path. Keep the state intact.",
        ) from exc


def _require_location(location: StorageLocation, path: Path, *, created: bool = False) -> None:
    try:
        ancestor = location.ancestor.lstat()
        matches = (
            path == location.path
            and path.is_relative_to(location.ancestor)
            and stat.S_ISDIR(ancestor.st_mode)
            and (ancestor.st_dev, ancestor.st_ino) == (location.device, location.inode)
        )
        if created:
            matches = matches and path.lstat().st_dev == location.device
        elif location.ancestor != path:
            matches = matches and not path.exists()
    except FileNotFoundError:
        matches = False
    if not matches:
        raise Problem(Reason.CHANGED, "Storage changed; check the location again")


def _path_remedy(paths: StoragePaths) -> str:
    registered_db = paths.registered_database
    if registered_db is not None and registered_db != paths.effective_database:
        return "Restore the registered database or correct the state directory, then recheck."
    registered_data = paths.registered_data
    if registered_data is not None and registered_data != paths.effective_data:
        return (
            "Restore the registered location or correct the data choice "
            f"from {paths.data_origin} before rechecking."
        )
    return ""


def _compatibility_status(reason: Reason) -> StoreStatus:
    if reason == Reason.MISSING:
        return StoreStatus.MISSING
    if reason == Reason.BLOCKED:
        return StoreStatus.BUSY
    if reason in (Reason.CONFLICT, Reason.CHANGED):
        return StoreStatus.AUTHORITY_CONFLICT
    return StoreStatus.UNAVAILABLE


@dataclass(frozen=True)
class Store:
    roots: Roots
    authority: Path
    timeout: float = 2.0

    @property
    def path(self) -> Path:
        return self.roots.state / "launcher.sqlite3"

    @property
    def registration(self) -> Path:
        return self.authority / "registration.json"

    def _scope(self) -> dict[str, object]:
        return {
            "database": str(self.path),
            "file": _identity(self.path, directory=False),
            "state": _identity(self.roots.state),
            "data_path": str(self.roots.data),
            "data": _identity(self.roots.data),
            "authority": _identity(self.authority),
        }

    def _registration_record(self) -> dict[str, object]:
        try:
            expected = _identity(self.registration, directory=False)
            fd = os.open(self.registration, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or [info.st_dev, info.st_ino] != expected
                    or not os.path.samestat(info, self.registration.lstat())
                ):
                    raise Problem(Reason.CHANGED, "Registration replaced")
                return _read_registration(stream)
        except FileNotFoundError as exc:
            raise RegistrationRefusal(
                RegistrationStatus.MISSING, "Authority registration is missing"
            ) from exc
        except RegistrationRefusal:
            raise
        except (OSError, Problem) as exc:
            raise RegistrationRefusal(
                RegistrationStatus.INACCESSIBLE, "Cannot safely read authority registration"
            ) from exc

    def _registered(self) -> str:
        return self._match_registration(self._registration_record())

    def _match_registration(self, record: dict[str, object]) -> str:
        if record["database"] != str(self.path):
            raise Problem(Reason.CONFLICT, "Another database manages this workstation")
        if record["data_path"] != str(self.roots.data):
            raise Problem(Reason.CHANGED, "Configured data path differs from registration")
        try:
            scope = self._scope()
        except FileNotFoundError as exc:
            subject = "database" if exc.filename == str(self.path) else "storage location"
            raise StoreRefusal(
                StoreStatus.MISSING,
                Reason.MISSING,
                f"Registered {subject} is missing",
                "Restore the registered mount or location and recheck. Keep the state intact.",
            ) from exc
        store = str(record["store"])
        if record != {**scope, "store": store}:
            raise Problem(Reason.CHANGED, "Registered store or storage identity changed")
        return store

    @contextmanager
    def _guard(self, exclusive: bool, *, validate_roots: bool = True) -> Iterator[int]:
        if validate_roots:
            self._validate_roots()
        with _errors():
            try:
                fd = os.open(self.authority, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError as exc:
                raise Problem(
                    Reason.MISSING, "Authority not found", remedy="Inspect storage"
                ) from exc
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if _identity(self.authority) != [info.st_dev, info.st_ino]:
                    raise Problem(Reason.CHANGED, "Authority replaced")
                yield fd
            finally:
                os.close(fd)

    @contextmanager
    def registered_authority(self) -> Iterator[tuple[int, str]]:
        """Hold the registered authority without keeping a SQLite transaction open."""
        with self._guard(False) as directory:
            yield directory, self.identity()

    @contextmanager
    def worker_lock(self, job_id: str) -> Iterator[bool]:
        """Exclude concurrent recovery; absence of this lock does not prove child exit."""
        if not job_id or any(c not in "0123456789abcdef-" for c in job_id) or len(job_id) != 36:
            raise Problem(Reason.INVALID, "Invalid job identity")
        with self._guard(False):
            self._require_compatible_store(self._registered())
            path = self.authority / f"worker-{job_id}.lock"
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                else:
                    yield True
            finally:
                os.close(fd)

    @contextmanager
    def upgrade_lock(self) -> Iterator[str]:
        with self._guard(True):
            yield self._registered()

    @contextmanager
    def _connect(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        mode = "rw" if write else "ro"
        with closing(
            sqlite3.connect(
                f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=self.timeout, autocommit=True
            )
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise Problem(Reason.UNSUPPORTED, "SQLite foreign keys unavailable")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise Problem(Reason.UNSUPPORTED, "Unsupported database journal mode")
            yield db

    def _require_compatible_store(self, store: str) -> int:
        # A read-write connection can recover a hot journal before it checks the schema.
        with self._connect(write=False) as db:
            db.execute("BEGIN")
            return validate_schema(db, store)

    def _validate_roots(self) -> None:
        roots = (
            self.roots.data,
            self.roots.state,
            self.roots.cache,
            self.roots.config,
            self.authority,
        )
        with _errors():
            if any(not p.is_absolute() or p != p.resolve() for p in roots) or any(
                a.is_relative_to(b) or b.is_relative_to(a) for a, b in combinations(roots, 2)
            ):
                raise Problem(Reason.INVALID, "Overlapping or noncanonical storage roots")

    def require_accessible_roots(self) -> None:
        for name, root in (
            ("database directory", self.roots.state),
            ("data location", self.roots.data),
        ):
            try:
                accessible = os.access(root, os.R_OK | os.W_OK | os.X_OK)
            except (OSError, ValueError) as exc:
                raise Problem(
                    Reason.UNAVAILABLE, "Cannot check registered storage permissions"
                ) from exc
            if not accessible:
                raise Problem(
                    Reason.DENIED,
                    f"Cannot access the registered {name}. Check the mount and permissions.",
                )

    def require_empty(self) -> None:
        """A missing authority alone does not prove this is a new store."""
        self._validate_roots()
        with _errors():
            try:
                self.authority.lstat()
            except FileNotFoundError:
                pass
            else:
                raise Problem(Reason.CONFLICT, "Authority already exists; inspect storage")
            for root in (self.roots.state, self.roots.data):
                try:
                    _identity(root)
                except FileNotFoundError:
                    continue
                if any(root.iterdir()):
                    raise Problem(Reason.CONFLICT, "Choose an empty directory for launcher storage")

    def initialize(self, *, location: StorageLocation | None = None) -> str:
        """Explicitly claim empty storage. Never resume incomplete initialization implicitly."""
        self._validate_roots()
        with _errors():
            if location is None and self.authority.exists():
                return self.identity()
            self.require_empty()
            if location:
                _require_location(location, self.roots.data)
            _create_parents(self.authority)
            self.authority.mkdir(mode=0o700)
            with _initialization(persistent=location is not None), self._guard(True) as fd:
                if location:
                    _require_location(location, self.roots.data)
                for root in (self.roots.state, self.roots.data):
                    _create_parents(root)
                    root.mkdir(mode=0o700, exist_ok=True)
                    _identity(root)
                    if any(root.iterdir()):
                        raise Problem(Reason.CONFLICT, "Storage no longer empty")
                data_identity = _identity(self.roots.data)
                if location:
                    _require_location(location, self.roots.data, created=True)
                self.path.touch(mode=0o600, exist_ok=False)
                store = str(uuid4())
                with self._connect(write=True) as db, _atomic(db):
                    initialize_schema(db, store)
                record = {**self._scope(), "store": store}
                if record["data"] != data_identity:
                    raise Problem(Reason.CHANGED, "Storage changed during initialization")
                record_fd = os.open(self.registration, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(record_fd, "w", encoding="utf-8") as stream:
                    stream.write(canonical(record))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(fd)
                if self._registered() != store:
                    raise Problem(Reason.CHANGED, "Registration changed during initialization")
                return store

    def _sync_registration(self, directory: int, record: dict[str, object]) -> None:
        """Confirm registration durability while the caller holds authority admission."""
        with _initialization(persistent=True):
            fd = os.open(
                self.registration.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            try:
                if not os.path.samestat(os.fstat(fd), self.registration.lstat()):
                    raise Problem(Reason.CHANGED, "Registration replaced")
                os.fsync(fd)
                os.fsync(directory)
                if self._registration_record() != record:
                    raise Problem(Reason.CHANGED, "Registration changed while syncing")
            finally:
                os.close(fd)

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._guard(False):
            store = self._registered()
            with self._connect(write=False) as db:
                db.execute("BEGIN")
                validate_schema(db, store)
                yield db

    @contextmanager
    def transaction(self, *, journal: bool = False) -> Iterator[sqlite3.Connection]:
        with self._guard(False):
            store = self._registered()
            self._require_compatible_store(store)
            with self._connect(write=True) as db, _atomic(db):
                validate_schema(db, store)
                if not journal:
                    require_available(db)
                yield db
                if self._registered() != store:
                    raise Problem(Reason.CHANGED, "Authority changed during operation")

    def identity(self) -> str:
        with self.read() as db:
            return str(db.execute("SELECT uuid FROM store").fetchone()[0])

    def compatibility(
        self, origin: DataOrigin = DataOrigin.DEFAULT, *, resolution_problem: Problem | None = None
    ) -> Finding:
        """Observe paths before validating SQLite, without opening a writer."""
        observed_at = time.time()
        expected = f"Launcher schema {MIN_SCHEMA} to {MAX_SCHEMA}"
        paths = StoragePaths(
            str(self.roots.data) if resolution_problem is None else None,
            origin,
            str(self.path),
            RegistrationStatus.INACCESSIBLE,
        )
        try:
            with self._guard(False, validate_roots=False):
                record = self._registration_record()
                paths = replace(
                    paths,
                    registration=RegistrationStatus.REGISTERED,
                    registered_data=str(record["data_path"]),
                    registered_database=str(record["database"]),
                )
                if resolution_problem is not None:
                    raise resolution_problem
                self._validate_roots()
                schema = self._require_compatible_store(self._match_registration(record))
        except Problem as error:
            if isinstance(error, RegistrationRefusal):
                paths = replace(paths, registration=error.status)
            elif (
                paths.registration == RegistrationStatus.INACCESSIBLE
                and error.reason == Reason.MISSING
            ):
                paths = replace(paths, registration=RegistrationStatus.MISSING)
            observed, status = (
                (error.schema, error.status)
                if isinstance(error, StoreRefusal)
                else (None, _compatibility_status(error.reason))
            )
            detail, reason, remedy = error.detail, error.reason, error.remedy
            if resolution_problem is not None:
                detail, reason = resolution_problem.detail, resolution_problem.reason
                remedy = f"Correct the data path from {origin} and recheck. Keep the state intact."
                status = StoreStatus.UNAVAILABLE
            else:
                remedy = _path_remedy(paths) or remedy
            return Finding(
                "store",
                "error",
                detail,
                observed_at,
                reason,
                expected,
                f"Launcher schema {observed}" if observed is not None else "Schema not verified",
                remedy or "Keep the state intact. Check the registered paths and authority.",
                fresh=status
                not in (StoreStatus.UNAVAILABLE, StoreStatus.BUSY, StoreStatus.INTERRUPTED),
                storage=StoreEvidence(status, observed, MIN_SCHEMA, MAX_SCHEMA),
                storage_paths=paths,
            )
        return Finding(
            "store",
            "info",
            "Registered launcher store is compatible",
            observed_at,
            expected=expected,
            observed=f"Launcher schema {schema}",
            storage=StoreEvidence(StoreStatus.COMPATIBLE, schema, MIN_SCHEMA, MAX_SCHEMA),
            storage_paths=paths,
        )

    @contextmanager
    def maintenance(self) -> Iterator[Maintenance]:
        """Hold exclusive client and worker admission through validation and activation."""
        with self.upgrade_lock() as store, self._connect(write=False) as db:
            validate_schema(db, store)
            if db.execute(
                "SELECT 1 FROM jobs WHERE ended IS NULL UNION ALL SELECT 1 FROM claims "
                "UNION ALL SELECT 1 FROM leases LIMIT 1"
            ).fetchone():
                raise Problem(Reason.BLOCKED, "Finish active Jobs and leases before activation")

            def check() -> None:
                if self._registered() != store:
                    raise Problem(Reason.CHANGED, "Authority changed during activation")
                validate_schema(db, store)

            yield Maintenance(self, store, db, check)
            check()


@dataclass(frozen=True)
class Maintenance:
    """Only valid inside Store.maintenance(). Never restore a backup over later writes."""

    store: Store
    identity: str
    db: sqlite3.Connection
    check: Callable[[], None]

    @property
    def version(self) -> int:
        return int(self.db.execute("PRAGMA user_version").fetchone()[0])

    @property
    def min_writer(self) -> int:
        return int(self.db.execute("SELECT min_writer FROM store").fetchone()[0])

    def _backup(self) -> Path:
        backup = self.store.authority / f"backup-{uuid4()}.sqlite3"
        backup.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(backup, autocommit=True, timeout=self.store.timeout)) as copy:
            copy.execute("PRAGMA foreign_keys=ON")
            copy.execute("PRAGMA trusted_schema=OFF")
            if copy.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise Problem(Reason.UNSUPPORTED, "Backup cannot enforce references")
            deadline = time.monotonic() + self.store.timeout

            def check_busy(status: int, _remaining: int, _total: int) -> None:
                busy = status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                if busy and time.monotonic() >= deadline:
                    raise Problem(Reason.BLOCKED, "Database busy during backup")

            self.db.backup(copy, pages=256, progress=check_busy, sleep=0.01)
            self._verify(copy)
        with backup.open("rb") as file:
            os.fsync(file.fileno())
        return backup

    def _verify(self, db: sqlite3.Connection) -> None:
        validate_schema(db, self.identity)
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"] or db.execute(
            "PRAGMA foreign_key_check"
        ).fetchone():
            raise Problem(Reason.UNAVAILABLE, "Database failed integrity check")

    def apply(self, target: int, probe: Callable[[Path], None] | None = None) -> Path:
        """Verify both clients against a backup without changing the live schema."""
        self.check()
        if target != self.version:
            raise Problem(Reason.UNSUPPORTED, "Incompatible database schema for activation")
        backup = self._backup()
        if probe:
            probe(backup)
        self.check()
        return backup
