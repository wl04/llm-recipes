import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Reason, Review, Step
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.processes import Result


class Denied:
    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/sudo":
            return Result(1, err="sudo: a password is required")
        return Result(1, err="permission denied while trying to connect to Docker")


def test_diagnose_does_not_create_store_or_challenge_on_denial(tmp_path: Path) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed", host=LinuxHost(tmp_path), run=Denied())

    findings = {check.subject: check for check in app.diagnose("host")}

    assert findings["store"].reason == Reason.MISSING
    assert findings["docker"].reason == Reason.INTERACTIVE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "origin", ["--data", "LLM_RECIPES_DATA", "settings.toml", "platform default"]
)
@pytest.mark.parametrize("missing_database", [False, True])
def test_doctor_reports_registered_and_effective_paths_when_data_differs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    origin: str,
    missing_database: bool,
) -> None:
    authority = tmp_path / "fixed"
    registered = tmp_path / "registered"
    store = launcher(registered, True, authority=authority).store
    store.initialize()
    if missing_database:
        store.path.unlink()
    registration = store.registration.read_bytes()
    effective = tmp_path / "effective"
    args = ["--offline", "--json", "doctor", "--store"]
    if origin == "--data":
        args[:0] = ["--data", str(effective)]
    elif origin == "LLM_RECIPES_DATA":
        monkeypatch.setenv(origin, str(effective))
    elif origin == "settings.toml":
        config = store.roots.config
        config.mkdir(parents=True)
        (config / origin).write_text(f"data = {json.dumps(str(effective))}\n")
    else:
        effective = Path(f"{tmp_path}/data/llm-recipes")

    assert main(args, authority=authority) == 0
    (finding,) = json.loads(capsys.readouterr().out)["result"]["findings"]

    assert finding["storage_paths"] == {
        "registered_data": str(registered),
        "effective_data": str(effective),
        "data_origin": origin,
        "registered_database": str(store.path),
        "effective_database": str(store.path),
        "registration": "registered",
    }
    assert finding["storage"]["schema"] is None
    assert "Restore the registered location" in finding["remedy"]
    assert origin in finding["remedy"]
    assert not effective.exists()
    assert store.path.exists() != missing_database
    assert store.registration.read_bytes() == registration


def test_doctor_reports_database_paths_when_state_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "fixed"
    store = launcher(None, True, authority=authority).store
    store.initialize()
    other = tmp_path / "other-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(other))

    assert main(["--offline", "--json", "doctor", "--store"], authority=authority) == 0
    (finding,) = json.loads(capsys.readouterr().out)["result"]["findings"]

    assert finding["storage_paths"]["registered_database"] == str(store.path)
    assert finding["storage_paths"]["effective_database"] == str(
        other / "llm-recipes/launcher.sqlite3"
    )
    assert finding["storage"]["schema"] is None
    assert not other.exists()


def test_doctor_exposes_registration_evidence_when_saved_settings_are_malformed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "fixed"
    store = launcher(None, True, authority=authority).store
    store.initialize()
    store.roots.config.mkdir(parents=True)
    settings = store.roots.config / "settings.toml"
    settings.write_text("[malformed")

    assert main(["--offline", "--json", "doctor", "--store"], authority=authority) == 0
    (finding,) = json.loads(capsys.readouterr().out)["result"]["findings"]

    assert finding["storage_paths"]["effective_data"] is None
    assert finding["storage_paths"]["data_origin"] == "settings.toml"
    assert finding["storage_paths"]["registered_data"] == str(store.roots.data)
    assert finding["storage"]["schema"] is None
    assert "settings.toml" in finding["remedy"]
    assert settings.read_text() == "[malformed"


@pytest.mark.parametrize("status", ["missing", "malformed", "inaccessible"])
def test_doctor_withholds_registered_paths_when_registration_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed")
    store = app.store
    store.initialize()
    if status == "missing":
        store.registration.unlink()
    elif status == "malformed":
        store.registration.write_text('{"data_path":"/unverified"}')
    else:
        open_file = os.open

        def deny(path: Path, flags: int) -> int:
            if path == store.registration:
                raise PermissionError("Synthetic registration denial")
            return open_file(path, flags)

        monkeypatch.setattr(os, "open", deny)
    database = store.path.read_bytes()

    (finding,) = app.diagnose("store")

    assert finding.storage_paths is not None
    assert finding.storage_paths.registration == status
    assert finding.storage_paths.registered_data is None
    assert finding.storage_paths.registered_database is None
    assert finding.storage is not None
    assert finding.storage.schema is None
    assert store.path.read_bytes() == database


@pytest.mark.parametrize(
    ("application", "version", "status", "observed"),
    [
        (0x4C4C4D52, 1, "legacy-schema", 1),
        (0x4C4C4D52, 2, "legacy-schema", 2),
        (0x4C4C4D52, 4, "newer-schema", 4),
        (0x12345678, 2, "unrelated-database", None),
    ],
)
def test_diagnose_store_reports_trusted_schema_before_refusing_incompatible_database(
    tmp_path: Path, application: int, version: int, status: str, observed: int | None
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed", run=Denied())
    store = app.store
    store.initialize()
    with closing(sqlite3.connect(store.path, autocommit=True)) as db:
        db.execute(f"PRAGMA application_id={application}")
        db.execute(f"PRAGMA user_version={version}")
    paths = (store.path, store.registration)
    before = tuple(path.read_bytes() for path in paths)

    (finding,) = app.diagnose("store")

    assert finding.reason == Reason.UNSUPPORTED
    assert finding.fresh
    assert finding.storage is not None
    assert finding.storage.status == status
    assert finding.storage.schema == observed
    assert (finding.storage.min_schema, finding.storage.max_schema) == (3, 3)
    assert "not migrated or deleted" in finding.remedy
    assert tuple(path.read_bytes() for path in paths) == before


@pytest.mark.parametrize("missing", [True, False])
def test_diagnose_store_distinguishes_missing_database_from_conflicting_registration(
    tmp_path: Path, missing: bool
) -> None:
    authority = tmp_path / "fixed"
    app = launcher(None, True, authority=authority)
    app.store.initialize()
    registration = app.store.registration.read_bytes()
    if missing:
        app.store.path.unlink()
    else:
        app = launcher(tmp_path / "other", True, authority=authority)

    (finding,) = app.diagnose("store")

    assert finding.storage is not None
    assert finding.storage.status == ("missing" if missing else "authority-conflict")
    if missing:
        assert finding.reason == Reason.MISSING
    assert finding.storage.schema is None
    assert app.store.registration.read_bytes() == registration


@pytest.mark.parametrize(
    "record", [b"{}", b"{", b'{"database":"/different.sqlite3","data_path":"/data"}']
)
def test_diagnose_store_reports_incomplete_authority_when_registration_is_invalid(
    tmp_path: Path, record: bytes
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    app.store.registration.write_bytes(record)
    database = app.store.path.read_bytes()

    (finding,) = app.diagnose("store")

    assert finding.reason == Reason.UNAVAILABLE
    assert not finding.fresh
    assert finding.storage is not None
    assert finding.storage.status == "unavailable"
    assert finding.storage.schema is None
    assert "registration" in finding.detail.lower()
    assert "Keep the state intact" in finding.remedy
    assert app.store.registration.read_bytes() == record
    assert app.store.path.read_bytes() == database


@pytest.mark.parametrize(
    ("field", "path"),
    [("database", "launcher.sqlite3"), ("data_path", "data"), ("database", "/bad\0/path")],
)
def test_diagnose_store_reports_malformed_registration_when_path_is_invalid(
    tmp_path: Path, field: str, path: str
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    registration = app.store.registration
    record = json.loads(registration.read_bytes())
    record[field] = path
    malformed = json.dumps(record).encode()
    registration.write_bytes(malformed)
    database = app.store.path.read_bytes()

    (finding,) = app.diagnose("store")

    assert finding.reason == Reason.UNAVAILABLE
    assert not finding.fresh
    assert finding.storage is not None
    assert finding.storage.status == "unavailable"
    assert finding.storage.schema is None
    assert "registration is incomplete or malformed" in finding.detail
    assert registration.read_bytes() == malformed
    assert app.store.path.read_bytes() == database


@pytest.mark.parametrize("field", ["file", "state", "data", "authority"])
@pytest.mark.parametrize(("component", "value"), [(0, False), (1, True)])
def test_diagnose_store_refuses_boolean_registration_identity_components(
    tmp_path: Path, field: str, component: int, value: bool
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    path = app.store.registration
    registered = path.read_bytes()
    record = json.loads(registered)
    assert all(type(part) is int for part in record[field])
    record[field][component] = value
    malformed = json.dumps(record).encode()
    path.write_bytes(malformed)
    database = app.store.path.read_bytes()

    (refused,) = app.diagnose("store")

    assert refused.reason == Reason.UNAVAILABLE
    assert refused.storage is not None
    assert refused.storage.status == "unavailable"
    assert refused.storage.schema is None
    assert "registration is incomplete or malformed" in refused.detail
    assert path.read_bytes() == malformed
    assert app.store.path.read_bytes() == database

    path.write_bytes(registered)
    (valid,) = app.diagnose("store")
    assert valid.storage is not None
    assert valid.storage.status == "compatible"
    assert valid.storage.schema == 3
    assert path.read_bytes() == registered
    assert app.store.path.read_bytes() == database


def test_diagnose_store_does_not_infer_schema_when_database_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()

    def inaccessible(*args: object, **kwargs: object) -> None:
        raise PermissionError("Synthetic access denial")

    monkeypatch.setattr(sqlite3, "connect", inaccessible)

    (finding,) = app.diagnose("store")

    assert finding.reason == Reason.UNAVAILABLE
    assert finding.storage is not None
    assert finding.storage.status == "unavailable"
    assert finding.storage.schema is None


def test_observe_denies_empty_inventory_on_database_conflict(tmp_path: Path) -> None:
    authority = tmp_path / "fixed"
    launcher(None, True, authority=authority).store.initialize()
    app = launcher(tmp_path / "other", True, authority=authority)

    snapshot = app.observe(Workspace.PROFILES)

    assert snapshot.problem == Reason.CHANGED
    assert snapshot.blockers
    assert not snapshot.fresh


def test_observe_separates_instance_denial_from_local_jobs(tmp_path: Path) -> None:
    app = launcher(None, True, authority=tmp_path / "fixed", host=LinuxHost(tmp_path), run=Denied())
    identity = app.store.initialize()
    receipt = app.jobs.admit(Review(identity, "build", "one", (Step("build", "one"),)), "s")

    unavailable = app.observe(Workspace.INSTANCES)
    jobs = app.observe(Workspace.JOBS)

    assert unavailable.problem == Reason.INTERACTIVE
    assert jobs.offline
    assert jobs.problem is None
    assert jobs.rows[0].key == receipt.job_id
    assert jobs.rows[0].state == "queued"

    assert app.diagnose("job", receipt.job_id)[0].observed == "queued"
    assert app.diagnose("job", "absent")[0].reason == Reason.MISSING


def test_reserve_rejects_competing_start_on_same_port(tmp_path: Path) -> None:
    from llm_recipes.domain.contracts import Problem
    from llm_recipes.infrastructure.database.endpoints import Endpoints

    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    ports = Endpoints(app.store)
    ports.reserve(8100, "a" * 64)

    with pytest.raises(Problem):
        ports.reserve(8100, "b" * 64)
