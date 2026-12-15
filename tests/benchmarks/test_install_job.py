from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState
from llm_recipes.benchmarks.installation import Tool
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Options, Problem, Reason, Step
from llm_recipes.infrastructure.processes import Result
from tests.benchmarks.installation.test_tool import Case
from tests.benchmarks.installation.test_tool import case as case
from tests.instances.external import External, Hardware
from tests.instances.test_runtime import approve, preview


def application(path: Path, case: Case) -> Launcher:
    app = launcher(None, False, authority=path / "authority", host=Hardware(path), run=External())
    app.store.initialize()
    return replace(app, tool_runner=case.run)


@pytest.mark.parametrize("fault", ["missing", "installer", "version", "options", "contents"])
def test_install_releases_claim_after_confirmed_prepublication_refusal(
    tmp_path: Path, case: Case, fault: str
) -> None:
    app = application(tmp_path, case)
    review = preview(app, case.request)
    key = approve(app, review, "first")
    good = replace(case.run)
    if fault == "missing":
        case.run.unavailable = True
    elif fault == "installer":
        case.run.uv = "uv 0.0.1"
    elif fault == "version":
        case.run.version = "incompatible"
    elif fault == "options":
        case.run.flags = "--unknown"
    else:
        case.run.corrupt = True

    result = app.run_worker(key, 1)

    assert result.state == JobState.FAILED, result.progress
    with pytest.raises(Problem) as absent:
        app.tool().inspect()
    assert absent.value.reason == Reason.MISSING
    app = replace(app, tool_runner=good)
    fresh = approve(app, preview(app, case.request), "retry")
    assert app.run_worker(fresh, 1).state == JobState.SUCCEEDED
    assert app.tool().inspect()


@pytest.mark.parametrize("at", [1, 2, 3, 4, 5])
def test_cancel_prevents_later_install_effects_and_allows_fresh_admission(
    tmp_path: Path, case: Case, at: int
) -> None:
    app = application(tmp_path, case)
    review = preview(app, case.request)
    key = approve(app, review, "install")

    def cancel(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = case.run(argv, foreground=foreground)
        if len(case.run.calls) == at:
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
        return result

    result = replace(app, tool_runner=cancel).run_worker(key, 1)

    assert len(case.run.calls) == at
    if result.state == JobState.UNCERTAIN:
        result = app.operations().reconcile(key, result.revision)
    assert result.state == JobState.CANCELLED
    assert len(case.run.calls) == at
    with pytest.raises(Problem) as absent:
        app.tool().inspect()
    assert absent.value.reason == Reason.MISSING
    assert approve(app, preview(app, case.request), "retry") != key


@pytest.mark.parametrize("lost", [True, False])
def test_cancel_preserves_installation_receipt_when_publication_already_committed(
    tmp_path: Path, case: Case, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    app = application(tmp_path, case)
    key = approve(app, preview(app, case.request), "install")
    perform = Tool.perform

    def race(self: Tool, step: Step, intent: str, *, recover: bool) -> Options:
        result = perform(self, step, intent, recover=recover)
        if not recover:
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
            if lost:
                raise RuntimeError("Lost publication acknowledgment")
        return result

    monkeypatch.setattr(Tool, "perform", race)

    result = app.run_worker(key, 1)

    if lost:
        assert result.state == JobState.UNCERTAIN
        result = app.operations().reconcile(key, result.revision)
    assert result.state == JobState.SUCCEEDED
    assert result.cancel_requested
    assert dict(result.progress[0].outputs)["installation"] == app.tool().inspect()[1]
    assert len(case.run.calls) == 5
