"""Two independently installed, offline processes share one temporary authority."""

import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.releases import activation
from tests.releases import _distribution as fixture

SCHEMA = """MIN_SCHEMA = 1
MAX_SCHEMA = 2
WRITER_SCHEMA = WRITER_LEVEL

def validate_schema(db, store):
    if db.execute("select uuid from store").fetchone()[0] != store:
        raise ValueError
    if not 1 <= db.execute("pragma user_version").fetchone()[0] <= 2:
        raise ValueError
    if db.execute("select min_writer from store").fetchone()[0] > WRITER_SCHEMA:
        raise ValueError
"""
CLIENT = """import json, sqlite3, sys
from pathlib import Path
from .infrastructure.database.schema import validate_schema

def main(*, authority=None):
    if sys.argv[1:] == ["--version"]:
        print("llm-recipes 0.2.0.dev0")
        return 0
    if sys.argv[1:] == ["--help"]:
        print("usage: llm-recipes")
        return 0
    assert sys.dont_write_bytecode and sys.flags.isolated
    info = json.loads((authority / "registration.json").read_text())
    with sqlite3.connect(info["database"]) as db:
        validate_schema(db, info["store"])
        if sys.argv[1] == "write":
            db.execute("INSERT INTO receipts VALUES('client','digest','saved',1,'succeeded',1)")
        print("IDENTITY", db.execute("PRAGMA user_version").fetchone()[0],
              db.execute("select count(*) from receipts").fetchone()[0],
              db.execute("select count(*) from resources").fetchone()[0])
"""


@dataclass(frozen=True)
class Case:
    store: Store
    entry: Path
    uv: Path

    def run(self, command: str = "read", *, status: int = 0) -> str:
        result = subprocess.run(
            [self.entry, command],
            cwd=self.entry.parent,
            capture_output=True,
            text=True,
            env={
                key: value
                for key, value in os.environ.items()
                if key.startswith("XDG_") or key == "HOME"
            },
            timeout=12,
            check=False,
        )
        assert result.returncode == status, result.stderr
        return result.stdout.strip()

    def release(self, name: str, *, writer: int = 2, schema: str = SCHEMA) -> tuple[Path, str]:
        source = self.entry.parent.parent / name
        source.mkdir()
        fixture.wheels(
            source,
            cli=CLIENT.replace("IDENTITY", name),
            schema=schema.replace("WRITER_LEVEL", str(writer)),
        )
        fixture.sdist(source)
        return source, fixture.manifest(source, maximum=2, writer=writer)

    def install(self, source: Path, digest: str, current: str = "") -> str:
        return activation.install(
            self.store, self.entry.parent, source, digest, self.uv, current
        ).active.digest


@pytest.fixture
def case(tmp_path: Path) -> Case:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    with store.transaction() as db:
        db.execute("INSERT INTO resources VALUES('saved','profile',1,'A','{}',NULL,'proof')")
    path = tmp_path / "bin"
    path.mkdir(mode=0o700)
    uv = shutil.which("uv")
    assert uv
    return Case(store, path / "llm-recipes", Path(uv).resolve(strict=True))


def test_rollback_preserves_new_writes_and_versions_after_upgrade(case: Case) -> None:
    old = case.install(*case.release("first", writer=1))
    assert case.run() == "first 1 0 1"
    before = case.entry.stat()
    new = case.install(*case.release("second"), current=old)
    assert case.run("write") == "second 2 1 1"

    backups = list(case.store.authority.glob("backup-*.sqlite3"))
    assert backups
    with closing(sqlite3.connect(backups[-1])) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (0,)
    active = activation.rollback(case.store, new, old)

    assert active.active.digest == old
    assert case.run() == "first 2 1 1"
    assert case.entry.stat().st_ino == before.st_ino
    assert activation.status(case.store).previous == active.previous
    assert active.previous
    assert active.previous.digest == new
    assert activation.rollback(case.store, old, new).active.digest == new
    assert case.run() == "second 2 1 1"


@pytest.mark.parametrize("after", [False, True])
def test_install_recovers_on_either_side_of_atomic_switch(
    case: Case, after: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = case.install(*case.release("first", writer=1))
    source, new = case.release("second")
    rename = os.replace

    def interrupt(src: Path, dst: Path) -> None:
        assert dst == case.store.authority / "activation.json"
        if after:
            rename(src, dst)
        raise SystemExit(99)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(SystemExit):
            case.install(source, new, current=old)

    assert case.run("write") == ("second" if after else "first") + " 2 1 1"
    assert case.install(source, new, current=old) == new
    assert case.run() == "second 2 1 1"
    assert activation.rollback(case.store, new, old).active.digest == old
    assert case.run() == "first 2 1 1"


def test_install_keeps_old_client_when_candidate_rejects_stable_entry_authority(
    case: Case,
) -> None:
    old = case.install(*case.release("first", writer=1))
    source = case.entry.parent.parent / "incompatible"
    source.mkdir()
    cli = CLIENT.replace("def main(*, authority=None):", "def main():")
    fixture.wheels(source, cli=cli, schema=SCHEMA.replace("WRITER_LEVEL", "2"))
    fixture.sdist(source)
    digest = fixture.manifest(source, maximum=2, writer=2)

    with pytest.raises(Problem):
        case.install(source, digest, current=old)

    assert activation.status(case.store).active.digest == old
    assert case.run() == "first 1 0 1"


@pytest.mark.parametrize("invalid", ["new-read", "old-read", "manifest", "writer"])
def test_install_rejects_incompatible_copy_before_live_migration(case: Case, invalid: str) -> None:
    incompatible = (
        SCHEMA + '\n    if db.execute("pragma user_version").fetchone()[0] == 2: raise ValueError\n'
    )
    old = case.install(
        *case.release("first", writer=1, schema=incompatible if invalid == "old-read" else SCHEMA)
    )
    source, digest = case.release(
        "second", schema=incompatible if invalid == "new-read" else SCHEMA
    )
    if invalid == "manifest":
        digest = fixture.manifest(source, minimum=2, maximum=3, writer=2)
    if invalid == "writer":
        digest = fixture.manifest(source, maximum=2, writer=1)

    with pytest.raises(Problem):
        case.install(source, digest, current=old)

    assert case.run() == "first 1 0 1"
    assert activation.status(case.store).active.digest == old


def test_rollback_refuses_older_writer_after_required_level_increases(case: Case) -> None:
    old = case.install(*case.release("first", writer=1))
    new = case.install(*case.release("second"), current=old)
    with case.store.transaction() as db:
        db.execute("UPDATE store SET min_writer=2")

    with pytest.raises(Problem):
        activation.rollback(case.store, new, old)

    assert case.run("write") == "second 2 1 1"


def test_install_refuses_conflicting_shim_and_unrelated_paths(case: Case) -> None:
    source, digest = case.release("first")
    case.entry.write_text("unrelated")

    with pytest.raises(Problem):
        case.install(source, digest)
    with pytest.raises(Problem):
        activation.install(case.store, case.store.roots.data, source, digest, case.uv, "")

    assert case.entry.read_text() == "unrelated"
    assert not (case.store.authority / "activation.json").exists()
    assert not list(case.store.roots.data.iterdir())


def test_install_refuses_active_jobs_and_clients_without_breaking_claims(case: Case) -> None:
    old = case.install(*case.release("first", writer=1))
    source, digest = case.release("second")
    jobs = Jobs(case.store)
    review = Review(
        case.store.identity(), "prepare", "profile", (Step("build", "a"),), claims=("gpu:0",)
    )
    receipt, _ = jobs.submit(review, "pending")

    with pytest.raises(Problem) as busy:
        case.install(source, digest, current=old)
    with case.store.read(), pytest.raises(Problem) as locked:
        case.install(source, digest, current=old)

    assert busy.value.reason == locked.value.reason == Reason.BLOCKED
    assert jobs.inspect_submission("pending") == receipt
    assert jobs.inspect_job(receipt.job_id).review.claims == ("gpu:0",)
    assert case.run() == "first 1 1 1"


@pytest.mark.parametrize("change", ["tree", "seal", "reseal"])
def test_start_refuses_changed_package_even_with_recomputed_seal(case: Case, change: str) -> None:
    from llm_recipes.infrastructure.releases import _files

    digest = case.install(*case.release("first"))
    (seal,) = case.store.authority.rglob("seal")
    if change == "seal":
        content = seal.read_bytes()
        seal.unlink()
        seal.write_bytes(content)
        seal.chmod(0o600)
    else:
        (seal.parent / "env/new").touch(mode=0o600)
        if change == "reseal":
            seal.write_bytes(_files.seal(seal.parent, digest))

    with pytest.raises(Problem):
        activation.status(case.store)
    assert case.run(status=3) == ""


def test_uninstall_removes_only_its_entry_and_retains_store(case: Case) -> None:
    digest = case.install(*case.release("first"))
    case.run("write")
    identity = case.store.identity()
    other = replace(case.store, roots=replace(case.store.roots, data=case.entry.parent / "other"))
    with pytest.raises(Problem):
        activation.uninstall(other, digest)
    with pytest.raises(Problem):
        activation.uninstall(case.store, "a" * 64)
    assert case.run() == "first 2 1 1"

    activation.uninstall(case.store, digest)

    assert not case.entry.exists()
    assert case.store.identity() == identity
    assert Jobs(case.store).inspect_submission("client")
    assert case.install(*case.release("next"))
    assert case.run() == "next 2 1 1"


def test_launcher_cli_selects_and_rolls_back_authenticated_kits(case: Case) -> None:
    from tests.instances.test_cli import call

    root = case.store.authority.parent
    first, old = case.release("first", writer=1)
    second, new = case.release("second")
    install = ("launcher", "install", "--bin", str(case.entry.parent), "--uv", str(case.uv))
    call(root, *install, str(first), "--digest", "a" * 64, status=3)
    assert not case.entry.exists()
    assert call(root, *install, str(first), "--digest", old)["active"]["digest"] == old
    call(root, *install, str(second), "--digest", new, status=3)
    call(root, *install, str(second), "--digest", new, "--current", old)
    assert call(root, "launcher", "status")["previous"]["digest"] == old
    assert case.run() == "second 2 0 1"

    call(root, "launcher", "rollback", "--current", new, "--digest", old)

    assert case.run() == "first 2 0 1"
    call(root, "launcher", "uninstall", "--current", new, status=3)
    assert case.entry.exists()
    call(root, "launcher", "uninstall", "--current", old)
    assert not case.entry.exists()
    call(root, "launcher", "status", status=3)


def test_uninstall_preserves_replaced_entry_with_identical_bytes(case: Case) -> None:
    digest = case.install(*case.release("first"))
    previous = case.entry.with_suffix(".old")
    case.entry.rename(previous)
    shutil.copy2(previous, case.entry)

    with pytest.raises(Problem):
        activation.uninstall(case.store, digest)

    assert case.entry.read_bytes() == previous.read_bytes()
