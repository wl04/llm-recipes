"""Only additive, rollback-compatible changes belong in this schema family."""

import sqlite3

from llm_recipes.application.contracts import StoreStatus
from llm_recipes.domain.contracts import Problem, Reason

APPLICATION_ID = 0x4C4C4D52
MIN_SCHEMA = 3
MAX_SCHEMA = 3
WRITER_SCHEMA = 3

_KEEP_STORE = "Existing data was not migrated or deleted. Keep it intact."
_COMPATIBLE_OR_FRESH = (
    f"{_KEEP_STORE} Use a launcher that supports the observed schema, or provision a fresh store "
    "with empty state and data and no existing launcher authority. Changing --data alone "
    "does not change the authority."
)


class StoreRefusal(Problem):
    def __init__(
        self,
        status: StoreStatus,
        reason: Reason,
        detail: str,
        remedy: str,
        *,
        schema: int | None = None,
    ) -> None:
        super().__init__(reason, detail, remedy=remedy)
        self.status = status
        self.schema = schema


def initialize_schema(db: sqlite3.Connection, store: str) -> None:
    # autocommit=True; the caller owns the surrounding explicit transaction.
    db.executescript("""
        PRAGMA application_id=0x4C4C4D52;
        PRAGMA user_version=3;
        CREATE TABLE store(uuid TEXT PRIMARY KEY, min_writer INTEGER NOT NULL) STRICT;
        CREATE TABLE resources(
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, revision INTEGER NOT NULL,
            label TEXT NOT NULL, payload TEXT NOT NULL, ownership TEXT, digest TEXT
        ) STRICT;
        CREATE INDEX by_kind ON resources(kind,label);
        CREATE TABLE edges(
            consumer TEXT REFERENCES resources ON DELETE CASCADE, role TEXT NOT NULL,
            input TEXT REFERENCES resources ON DELETE RESTRICT, PRIMARY KEY(consumer,role,input)
        ) STRICT;
        CREATE INDEX consumers ON edges(input);
        CREATE TABLE receipts(
            submission TEXT PRIMARY KEY, digest TEXT NOT NULL, job TEXT UNIQUE NOT NULL,
            admitted REAL NOT NULL, disposition TEXT NOT NULL, cleared INTEGER NOT NULL DEFAULT 0
        ) STRICT;
        CREATE INDEX recent_receipts ON receipts(admitted DESC);
        CREATE TABLE jobs(
            id TEXT PRIMARY KEY REFERENCES receipts(job), review TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL, owner TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
            active_intent TEXT, verified INTEGER NOT NULL DEFAULT 0,
            pending_terminal TEXT,
            started REAL, ended REAL, attempt INTEGER NOT NULL DEFAULT 1, parent TEXT
        ) STRICT;
        CREATE INDEX jobs_by_state ON jobs(state);
        CREATE TABLE steps(
            job TEXT REFERENCES jobs ON DELETE CASCADE, position INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'unstarted', intent TEXT UNIQUE,
            detail TEXT NOT NULL DEFAULT '', completed INTEGER, total INTEGER,
            outputs TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(job,position)
        ) STRICT;
        CREATE TABLE claims(key TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs) STRICT;
        CREATE INDEX job_claims ON claims(job);
        CREATE TABLE endpoints(
            port INTEGER PRIMARY KEY CHECK(port BETWEEN 1 AND 65535), service TEXT NOT NULL,
            docker_object TEXT UNIQUE, uri TEXT, daemon TEXT, container TEXT,
            instance TEXT UNIQUE, intent TEXT, revision INTEGER NOT NULL DEFAULT 1
        ) STRICT;
        CREATE TABLE clients(
            key TEXT PRIMARY KEY, port INTEGER NOT NULL REFERENCES endpoints,
            fingerprint TEXT NOT NULL, pending TEXT
        ) STRICT;
        CREATE TABLE leases(
            id TEXT PRIMARY KEY, port INTEGER NOT NULL REFERENCES endpoints,
            instance TEXT NOT NULL, purpose TEXT NOT NULL
        ) STRICT;
    """)
    db.execute("INSERT INTO store VALUES (?,?)", (store, MIN_SCHEMA))
    validate_schema(db, store)


def validate_schema(db: sqlite3.Connection, store: str) -> int:
    if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
        raise StoreRefusal(
            StoreStatus.UNRELATED_DATABASE,
            Reason.UNSUPPORTED,
            "Database is not a launcher store",
            f"{_KEEP_STORE} Check that registration points to the correct database.",
        )
    number = int(db.execute("PRAGMA user_version").fetchone()[0])
    supported = f"Launcher schema {number}; supported range {MIN_SCHEMA} to {MAX_SCHEMA}"
    if not MIN_SCHEMA <= number <= MAX_SCHEMA:
        if number in (1, 2):
            status, detail = StoreStatus.LEGACY_SCHEMA, "This launcher requires a fresh store"
        elif number > MAX_SCHEMA:
            status, detail = StoreStatus.NEWER_SCHEMA, "This launcher cannot open a newer store"
        else:
            status, detail = StoreStatus.UNSUPPORTED_SCHEMA, "Incompatible database schema"
        raise StoreRefusal(
            status,
            Reason.UNSUPPORTED,
            f"{detail}. {supported}",
            _COMPATIBLE_OR_FRESH,
            schema=number,
        )
    rows = db.execute("SELECT uuid, min_writer FROM store LIMIT 2").fetchall()
    if len(rows) != 1 or rows[0][0] != store:
        raise StoreRefusal(
            StoreStatus.AUTHORITY_CONFLICT,
            Reason.CHANGED,
            "Database does not match workstation registration",
            "Keep the state intact and check the registered database and authority.",
            schema=number,
        )
    if not MIN_SCHEMA <= rows[0][1] <= WRITER_SCHEMA:
        raise StoreRefusal(
            StoreStatus.UNSUPPORTED_WRITER,
            Reason.UNSUPPORTED,
            f"Database requires a different writer. {supported}",
            f"{_KEEP_STORE} Use a launcher that supports this store's writer requirement.",
            schema=number,
        )
    return number
