from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState
from llm_recipes.application.verification import Verifier
from tests.benchmarks.installation.test_tool import Case
from tests.benchmarks.installation.test_tool import case as case
from tests.benchmarks.test_betterbench import USAGE, native
from tests.benchmarks.test_workflow import Child, install, workload
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_lifecycle import prepared, ready, start
from tests.instances.test_runtime import preview
from tests.instances.test_verification import CONTENT, DONE, STOP


def test_benchmark_requires_separately_approved_install_before_inspected_quick_run(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile = prepared(tmp_path, External())
    live = start(app, profile)
    child = Child(native().replace(b"5353", b"5190").replace(b"model-id", b"local-api"))

    def api(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        return (CONTENT + STOP + USAGE + DONE).replace(b"model-id", b"local-api")

    app = replace(app, benchmark_process=child, tool_runner=case.run, verifier=Verifier(api))
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    run = ("benchmark", "run", live.key)
    absent = call(tmp_path, *run, status=3)
    assert absent["reason"] == "missing"
    assert not case.run.calls
    assert not child.calls
    assert call(tmp_path, "connect", live.key)["served_id"] == "local-api"
    setup = ("benchmark", "install", str(case.source))
    review = call(tmp_path, *setup)
    assert review["claims"] == ["benchmark:betterbench"]
    assert not case.run.calls
    queued = call(
        tmp_path, *setup, "--approve", review["digest"], "--submission-id", "install-tool"
    )
    assert app.run_worker(queued["job_id"], 1).state == JobState.SUCCEEDED
    assert not child.calls
    count = len(case.run.calls)
    approved = call(tmp_path, *run, "--dry-run")
    assert "--quick" in dict(approved["facts"])["invocation"]
    assert len(case.run.calls) == count
    assert not child.calls
    queued = call(tmp_path, *run, "--approve", approved["digest"], "--submission-id", "load")

    result = app.run_worker(queued["job_id"], 1)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert len(child.calls) == 1
    assert child.calls[0][:4] == app.tool().inspect()[0]
    (item,) = call(tmp_path, "reports", "list")["reports"]
    report = call(tmp_path, "reports", "show", item["id"])
    assert report["result"]["outcome"] == "complete"
    assert report["provider"] == "betterbench"
    output = tmp_path / "published"
    call(tmp_path, "reports", "export", item["id"], "--output", str(output))
    assert (output / "results.json").read_bytes() == child.payload
    assert call(tmp_path, "reports", "export", item["id"], "--output", str(output), status=3)
    receipt = call(tmp_path, *run, "--approve", approved["digest"], "--submission-id", "load")
    assert receipt["job_id"] == result.id
    assert len(child.calls) == 1


@pytest.mark.parametrize("mode", ["temporary", "instance"])
def test_benchmark_previews_same_profile_workload_through_cli_and_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    app, profile = prepared(tmp_path, External())
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    install(monkeypatch, Child())
    target = ("benchmark", "run", profile.id, "--provider", "probe", "--preset", "tiny")
    options: tuple[str, ...]
    if mode == "instance":
        live = start(app, profile)
        options = ("--instance", live.key)
        request = workload(profile.id, instance=live.key)
    else:
        options = ("--temporary",)
        request = workload(profile.id, temporary=True)

    review = call(tmp_path, *target, *options)

    assert review["digest"] == preview(app, request).digest
    assert call(tmp_path, *target, "--temporary", "--instance", "other", status=2)
    assert call(tmp_path, *target, "--endpoint", "http://example.invalid", status=2)
    assert not any(job.review.operation == "benchmark" for job in app.jobs.recent())
