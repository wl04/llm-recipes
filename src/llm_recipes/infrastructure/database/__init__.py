"""One workstation authority. Every operation reopens and checks its registered store."""

import fcntl
import os
import pwd
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from uuid import uuid4

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.paths import Roots

from .reservations import require_available
from .schema import initialize_schema, validate_schema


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


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OSError) as exc:
        if isinstance(exc, sqlite3.IntegrityError):
            raise Problem(Reason.CONFLICT, "Conflicting resource or reference") from exc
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

    def _registered(self) -> str:
        try:
            _identity(self.registration, directory=False)
            with self.registration.open("rb") as stream:
                record = document(stream.read(8193), limit=8192)
            if record.get("database") != str(self.path):
                raise Problem(Reason.CONFLICT, "Another database manages this workstation")
            if record.get("data_path") != str(self.roots.data):
                raise Problem(Reason.CHANGED, "Configured data path differs from registration")
            store = record.pop("store", None)
            if not isinstance(store, str) or not store or record != self._scope():
                raise Problem(Reason.CHANGED, "Registered store or storage identity changed")
        except FileNotFoundError as exc:
            raise Problem(Reason.UNAVAILABLE, "Incomplete authority; inspect storage") from exc
        return store

    @contextmanager
    def _guard(self, exclusive: bool) -> Iterator[int]:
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
    def worker_lock(self, job_id: str) -> Iterator[bool]:
        """Exclude concurrent recovery; absence of this lock does not prove child exit."""
        if not job_id or any(c not in "0123456789abcdef-" for c in job_id) or len(job_id) != 36:
            raise Problem(Reason.INVALID, "Invalid job identity")
        with self._guard(False):
            self._registered()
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

    def initialize(self) -> str:
        """Explicitly claim empty storage. Never resume incomplete initialization implicitly."""
        self._validate_roots()
        with _errors():
            if self.authority.exists():
                return self.identity()
            for root in (self.roots.state, self.roots.data):
                if root.exists() and any(root.iterdir()):
                    raise Problem(Reason.CONFLICT, "Refusing to adopt an existing directory")
            _create_parents(self.authority)
            self.authority.mkdir(mode=0o700)
            with self._guard(True) as fd:
                for root in (self.roots.state, self.roots.data):
                    _create_parents(root)
                    root.mkdir(mode=0o700, exist_ok=True)
                    _identity(root)
                    if any(root.iterdir()):
                        raise Problem(Reason.CONFLICT, "Storage no longer empty")
                self.path.touch(mode=0o600, exist_ok=False)
                store = str(uuid4())
                with self._connect(write=True) as db, _atomic(db):
                    initialize_schema(db, store)
                record = {**self._scope(), "store": store}
                record_fd = os.open(self.registration, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(record_fd, "w", encoding="utf-8") as stream:
                    stream.write(canonical(record))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(fd)
                return store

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
            with self._connect(write=True) as db:
                validate_schema(db, store)
                with _atomic(db):
                    validate_schema(db, store)
                    if not journal:
                        require_available(db)
                    yield db
                    if self._registered() != store:
                        raise Problem(Reason.CHANGED, "Authority changed during operation")

    def migrate(self) -> Path | None:
        """Back up and apply compatible migrations under exclusive admission control."""
        with self.upgrade_lock() as store, self._connect(write=True) as db:
            validate_schema(db, store)
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                return None
            backup = self.authority / f"backup-{uuid4()}.sqlite3"
            backup.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(backup, autocommit=True, timeout=self.timeout)) as copy:
                copy.execute("PRAGMA foreign_keys=ON")
                if copy.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                    raise Problem(Reason.UNSUPPORTED, "Backup cannot enforce references")
                deadline = time.monotonic() + self.timeout

                def check_busy(status: int, _remaining: int, _total: int) -> None:
                    busy = status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                    if busy and time.monotonic() >= deadline:
                        raise Problem(Reason.BLOCKED, "Database busy during backup")

                db.backup(copy, pages=256, progress=check_busy, sleep=0.01)
                validate_schema(copy, store)
                if (
                    copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or copy.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise Problem(Reason.UNAVAILABLE, "Backup failed integrity check")
            with _atomic(db):
                db.execute("CREATE INDEX recent_receipts ON receipts(admitted DESC)")
                db.execute("CREATE INDEX jobs_by_state ON jobs(state)")
                db.execute("PRAGMA user_version=2")
                validate_schema(db, store)
                if self._registered() != store:
                    raise Problem(Reason.CHANGED, "Authority changed during migration")
            return backup

    def identity(self) -> str:
        with self.read() as db:
            return str(db.execute("SELECT uuid FROM store").fetchone()[0])
