from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import launcher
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
