import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.cli import main
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import preview


def call(root: Path, *args: str, status: int = 0) -> dict[str, Any]:
    output = StringIO()
    with redirect_stdout(output):
        code = main([*args, "--json"], authority=root / "authority")
    assert code == status, output.getvalue()
    response: dict[str, Any] = json.loads(output.getvalue())
    assert response["schema"] == 1
    return dict(response["error" if code else "result"])


@pytest.mark.parametrize("matched", [True, False])
def test_import_returns_device_revision_without_internal_gpu_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matched: bool
) -> None:
    app, profile = selected(tmp_path, External(), pinned=True)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    path = tmp_path / "draft.json"
    app.editor().export(profile.id, profile.revision, path)
    if not matched:
        monkeypatch.setattr(Hardware, "gpus", lambda _host: ())

    result = call(tmp_path, "profiles", "import", str(path))

    assert result["device_revision"] == (str(DEVICE.unique_id) if matched else "")
    assert "hardware" not in result


def test_profiles_expose_revision_checked_edits_and_portable_drafts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, original = selected(tmp_path, External(), pinned=True)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    draft = original.draft
    args = (
        "profiles",
        "create",
        "--name",
        "New",
        "--model",
        draft.model,
        "--release",
        draft.release,
        "--port",
        "5190",
        "--device",
        DEVICE.claim,
        "--served-id",
        "local-api",
    )
    assert call(tmp_path, "profiles", "devices")["devices"][0]["claim"] == DEVICE.claim
    created = call(tmp_path, *args)
    file = tmp_path / "portable.json"
    key = created["id"]

    updated = call(
        tmp_path, "profiles", "edit", key, "--revision", "1", "--settings", '{"context":4096}'
    )

    assert updated["revision"] == 2
    assert dict(updated["effective"])["context"] == 4096
    assert call(tmp_path, "profiles", "show", key) == updated
    duplicate = call(tmp_path, "profiles", "duplicate", key, "--revision", "2", "--name", "Copy")
    assert duplicate["id"] != key
    call(tmp_path, "profiles", "remove", key, "--revision", "1", status=3)
    call(tmp_path, "profiles", "export", key, "--output", str(file))
    assert str(tmp_path) not in file.read_text()
    call(tmp_path, "profiles", "export", key, "--output", str(file), status=3)
    call(tmp_path, "profiles", "remove", key, "--revision", "2")
    imported = call(tmp_path, "profiles", "import", str(file))
    assert not imported["blockers"]
    assert imported["draft"]["name"] == "New"
    assert len(call(tmp_path, "profiles", "list")["rows"]) == 2
    call(tmp_path, *args, "--settings", '{"context":4096,"context":8192}', status=2)


def test_start_uses_exact_service_approval_and_exposes_connection_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    review = preview(app, Request("instances.start", profile.id))
    args = ("start", profile.id)
    plan = call(tmp_path, *args, "--dry-run")
    assert plan["digest"] == review.digest
    assert run.effects.count("start") == 1

    receipt = call(tmp_path, *args, "--approve", review.digest, "--submission-id", "cli")

    assert app.run_worker(receipt["job_id"], 1).state == JobState.SUCCEEDED
    (row,) = call(tmp_path, "instances", "list")["rows"]
    key = row["key"]
    assert call(tmp_path, "logs", key, "--limit", "1")["lines"] == ["ready"]
    assert call(tmp_path, "connect", key)["served_id"] == "local-api"
    assert call(tmp_path, "verify", key, "--streaming")["operation"] == "instances.verify"
    assert call(tmp_path, "endpoints", "list")["rows"][0]["key"] == "port:5190"
    assert call(tmp_path, "stop", key)["operation"] == "instances.stop"
    assert "stop" not in run.effects


def test_resume_rejects_stale_queued_revision_in_both_execution_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from llm_recipes.domain.contracts import Reason

    run = External()
    app, profile = prepared(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    args = ("start", profile.id)
    digest = call(tmp_path, *args)["digest"]
    key = call(tmp_path, *args, "--approve", digest, "--submission-id", "pending")["job_id"]
    before = run.effects.copy()
    resume = ("jobs", "resume", key, "--revision", "2")

    ordinary = call(tmp_path, *resume, status=3)
    foreground = call(tmp_path, *resume, "--foreground", status=3)

    assert ordinary["reason"] == Reason.CHANGED
    assert foreground == ordinary
    assert app.jobs.inspect_job(key).state == JobState.QUEUED
    assert run.effects == before


@pytest.mark.parametrize("sudo_rs", [False, True], ids=["sudo", "sudo-rs"])
def test_resume_runs_queued_worker_in_foreground_when_grant_is_terminal_scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sudo_rs: bool,
) -> None:
    from dataclasses import replace

    from llm_recipes.domain.contracts import Problem, Reason
    from llm_recipes.infrastructure.processes import Result

    run = External()
    app, profile = prepared(tmp_path, run)
    terminal = True
    flags = ("-n", "--") if sudo_rs else ("-n", "-N", "--")
    version = "sudo-rs 0.2.14-1ubuntu4.2" if sudo_rs else "Sudo version 1.9.17p2"
    prompt = "interactive authentication is required" if sudo_rs else "a password is required"

    def runner(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/docker":
            return Result(1, err="permission denied")
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, version)
        prefix = ("/usr/bin/sudo", *flags)
        assert argv[: len(prefix)] == prefix
        if not terminal:
            return Result(1, err=f"sudo: {prompt}")
        return run(argv[len(prefix) :])

    app = replace(app, docker=replace(app.docker, run=runner, long_run=runner))
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    args = ("start", profile.id)
    digest = call(tmp_path, *args)["digest"]
    receipt = call(tmp_path, *args, "--approve", digest, "--submission-id", "tty")
    key = receipt["job_id"]
    terminal = False
    with pytest.raises(Problem) as refusal:
        app.run_worker(key, 1)
    assert refusal.value.reason == Reason.INTERACTIVE
    assert app.jobs.inspect_job(key).state == JobState.QUEUED
    terminal = True
    resume = ("jobs", "resume", key, "--foreground", "--revision", "1")

    result = call(tmp_path, *resume)

    assert result["state"] == "succeeded"
    assert call(tmp_path, *resume) == result
    assert run.effects.count("start") == 2
    assert call(tmp_path, "jobs", "submission", "tty")["job_id"] == key
