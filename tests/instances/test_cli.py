import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.cli import main
from tests.instances.external import DEVICE, External
from tests.instances.test_lifecycle import prepared
from tests.instances.test_runtime import preview


def call(root: Path, *args: str, status: int = 0) -> dict[str, Any]:
    output = StringIO()
    with redirect_stdout(output):
        code = main([*args, "--json"], authority=root / "authority")
    assert code == status, output.getvalue()
    response: dict[str, Any] = json.loads(output.getvalue())
    assert response["schema"] == 1
    return dict(response["error" if code else "result"])


def test_profiles_expose_revision_checked_edits_and_portable_drafts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, original = prepared(tmp_path, External())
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
