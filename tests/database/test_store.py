import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.paths import Roots


def test_open_does_not_initialize_missing_authority(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")

    with pytest.raises(Problem) as failure:
        store.identity()

    assert failure.value.reason == Reason.MISSING
    assert not list(tmp_path.iterdir())


def test_initialize_creates_private_missing_parents_without_changing_existing_permissions(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "existing"
    shared.mkdir()
    shared.chmod(0o775)
    data = shared / "one" / "two" / "data"
    store = Store(replace(Roots.resolve(), data=data), tmp_path / "fixed")

    previous = os.umask(0o002)
    try:
        store.initialize()
    finally:
        os.umask(previous)

    for directory in (data, data.parent, data.parent.parent):
        assert directory.stat().st_mode & 0o777 == 0o700
    assert shared.stat().st_mode & 0o777 == 0o775


def test_initialize_refuses_second_store_under_alternate_xdg(tmp_path: Path) -> None:
    roots = Roots.resolve()
    original = Store(roots, tmp_path / "fixed")
    identity = original.initialize()
    alternate = Store(replace(roots, state=tmp_path / "other"), tmp_path / "fixed")

    with pytest.raises(Problem) as failure:
        alternate.initialize()

    assert failure.value.reason == Reason.CONFLICT
    assert not alternate.path.exists()
    assert original.identity() == identity


def test_identity_rejects_database_clone_even_with_same_uuid(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()
    old = store.path.rename(tmp_path / "previous")
    shutil.copyfile(old, store.path)

    with pytest.raises(Problem) as failure:
        store.identity()

    assert failure.value.reason == Reason.CHANGED


@pytest.mark.parametrize("substitution", ["missing", "directory", "symlink"])
def test_open_refuses_replaced_data_root_without_reinitializing(
    tmp_path: Path, substitution: str
) -> None:
    roots = Roots.resolve()
    store = Store(roots, tmp_path / "fixed")
    store.initialize()
    old = roots.data.rename(tmp_path / "old")
    if substitution == "symlink":
        roots.data.symlink_to(old)
    if substitution == "directory":
        roots.data.mkdir()

    with pytest.raises(Problem):
        store.identity()
    with pytest.raises(Problem):
        store.initialize()

    assert roots.data.exists() == (substitution != "missing")


def test_initialize_rejects_overlapping_managed_roots(tmp_path: Path) -> None:
    roots = Roots.resolve()
    store = Store(replace(roots, data=roots.state / "models"), tmp_path / "fixed")

    with pytest.raises(Problem):
        store.initialize()

    assert not store.path.exists()


def test_initialize_preserves_external_files_in_nonempty_root(tmp_path: Path) -> None:
    roots = Roots.resolve()
    roots.data.mkdir(parents=True)
    external = roots.data / "existing"
    external.write_bytes(b"external")

    with pytest.raises(Problem):
        Store(roots, tmp_path / "fixed").initialize()

    assert external.read_bytes() == b"external"


def test_write_rolls_back_on_exception_and_enforces_foreign_keys(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()

    def abort() -> None:
        with store.transaction() as db:
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            db.execute("CREATE TABLE extra(id INTEGER)")
            raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        abort()

    with store.read() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='extra'").fetchone() is None
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("version", [1, 2])
def test_initialize_refuses_legacy_store_without_writes(tmp_path: Path, version: int) -> None:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    with closing(sqlite3.connect(store.path, autocommit=True)) as db:
        db.execute(f"PRAGMA user_version={version}")
        db.execute("UPDATE store SET min_writer=?", (version,))
    before = store.path.read_bytes(), store.registration.read_bytes()

    with pytest.raises(Problem, match="This launcher requires a fresh store"):
        store.initialize()

    assert (store.path.read_bytes(), store.registration.read_bytes()) == before


def test_open_rejects_incompatible_schema_without_writes(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()
    with closing(sqlite3.connect(store.path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=999")
    contents = store.path.read_bytes()

    with pytest.raises(Problem) as failure:
        store.identity()

    assert failure.value.reason == Reason.UNSUPPORTED
    assert store.path.read_bytes() == contents


def test_writer_refuses_admission_during_upgrade(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()

    with store.upgrade_lock(), pytest.raises(Problem) as failure, store.transaction():
        pytest.fail("Writer entered under upgrade lock")

    assert failure.value.reason == Reason.BLOCKED


def test_transaction_exposes_contention_without_partial_writes(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed", timeout=0.01)
    store.initialize()

    with store.transaction(), pytest.raises(Problem) as failure, store.transaction():
        pytest.fail("Writer entered during conflicting operation")

    assert failure.value.reason == Reason.BLOCKED


def test_activation_backup_preserves_live_store_when_verified(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    identity = store.initialize()
    before = store.path.read_bytes()

    with store.maintenance() as window:
        backup = window.apply(window.version)

    with closing(sqlite3.connect(backup, autocommit=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert db.execute("SELECT uuid FROM store").fetchone()[0] == identity
    assert store.path.read_bytes() == before


def test_open_rejects_cache_overlapping_existing_state(tmp_path: Path) -> None:
    roots = Roots.resolve()
    store = Store(roots, tmp_path / "fixed")
    store.initialize()
    alternate = Store(replace(roots, cache=roots.state), store.authority)

    with pytest.raises(Problem):
        alternate.identity()


def test_backup_stops_on_busy_deadline_and_preserves_live_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from collections.abc import Callable
    from functools import partial

    store = Store(Roots.resolve(), tmp_path / "fixed", timeout=0.02)
    store.initialize()
    connect = sqlite3.connect

    class Contended(sqlite3.Connection):
        def backup(
            self,
            target: sqlite3.Connection,
            *,
            pages: int = -1,
            progress: Callable[[int, int, int], object] | None = None,
            name: str = "main",
            sleep: float = 0.25,
        ) -> None:
            with closing(connect(store.path, autocommit=True, check_same_thread=False)) as other:
                other.execute("BEGIN EXCLUSIVE")
                release = threading.Timer(1, lambda: other.execute("ROLLBACK"))
                release.start()
                try:
                    super().backup(target, pages=pages, progress=progress, name=name, sleep=sleep)
                finally:
                    release.cancel()
                    release.join()

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", partial(connect, factory=Contended))
        with store.maintenance() as window, pytest.raises(Problem) as failure:
            window.apply(window.version)

    assert failure.value.reason == Reason.BLOCKED
    with store.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3


def test_activation_backup_refuses_schema_change_without_creating_backup(tmp_path: Path) -> None:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()
    before = store.path.read_bytes()

    with (
        store.maintenance() as window,
        pytest.raises(Problem, match="Incompatible database schema"),
    ):
        window.apply(window.version + 1)

    assert store.path.read_bytes() == before
    assert not list(store.authority.glob("backup-*.sqlite3"))
