import json
from dataclasses import asdict
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.cli import main
from tests.preparation.fixtures import Engine
from tests.preparation.test_execution import start
from tests.preparation.test_planner import BUILD, PREPARE, VERIFY


@pytest.mark.parametrize(
    ("intent", "args"),
    [
        (PREPARE, ["prepare", "one"]),
        (VERIFY, ["prepare", "one", "--verify", "two", "--verify", "one"]),
        (BUILD, ["--offline", "runtimes", "build", "release"]),
    ],
)
def test_preview_and_approve_match_service_and_recover_same_receipt_on_restart(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    intent: Request,
    args: list[str],
) -> None:
    engine = Engine()
    app = start(tmp_path, engine)
    factory = bootstrap.launcher
    authority = app.store.authority

    def with_adapter(data: Path | None, offline: bool, *, authority: Path) -> bootstrap.Launcher:
        return factory(data, offline, authority=authority, preparation=engine)

    monkeypatch.setattr(bootstrap, "launcher", with_adapter)
    scope = Workspace.PROFILES if intent.operation == "prepare" else Workspace.RUNTIMES
    review = app.operations().preview(intent, app.observe(scope))

    assert main(["--json", *args, "--dry-run"], authority=authority) == 0
    preview = json.loads(capsys.readouterr().out)["result"]

    assert preview == json.loads(json.dumps({**asdict(review), "digest": review.digest}))
    assert not app.jobs.recent()
    approval = ["--json", *args, "--approve", review.digest, "--submission-id", "cpu"]
    assert main(approval, authority=authority) == 0
    receipt = json.loads(capsys.readouterr().out)["result"]
    assert app.run_worker(receipt["job_id"], 1).state == JobState.SUCCEEDED
    assert main(approval, authority=authority) == 0
    confirmed = json.loads(capsys.readouterr().out)["result"]
    assert confirmed["job_id"] == receipt["job_id"]
    assert confirmed["disposition"] == "succeeded"
    assert len(app.jobs.recent()) == 1


def test_retry_approves_only_confirmed_failure_with_explicit_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = Engine(fail="image")
    app = start(tmp_path, engine)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: app)
    ops = app.operations(spawn=lambda *_: None)
    review = ops.preview(PREPARE, app.observe(Workspace.PROFILES))
    initial = app.jobs.admit(review, "failed")
    job = app.run_worker(initial.job_id, 1)
    engine.fail = ""
    args = ["--json", "jobs", "retry", job.id, "--revision", str(job.revision)]
    assert main(args, authority=app.store.authority) == 0
    retry = json.loads(capsys.readouterr().out)["result"]
    assert [step["target"] for step in retry["steps"]] == ["image"]

    approved = [*args, "--approve", retry["digest"], "--submission-id", "retry"]
    assert main(approved, authority=app.store.authority) == 0

    receipt = json.loads(capsys.readouterr().out)["result"]
    assert app.run_worker(receipt["job_id"], 1).state == JobState.SUCCEEDED
    assert [w.step.target for w in engine.attempts] == ["projector", "image", "image"]


def test_approve_requires_fresh_digest_when_another_writer_completed_a_reusable_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.preparation.test_execution import admit

    app = start(tmp_path, Engine(reuse=True))
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: app)
    args = ["--json", "prepare", "one"]
    assert main(args, authority=app.store.authority) == 0
    digest = json.loads(capsys.readouterr().out)["result"]["digest"]
    other = admit(app, BUILD, "writer")
    assert app.run_worker(other.job_id, 1).state == JobState.SUCCEEDED

    code = main(
        [*args, "--approve", digest, "--submission-id", "later"], authority=app.store.authority
    )

    assert code != 0
    assert "changed" in capsys.readouterr().out
    assert not app.jobs.inspect_submission("later")
