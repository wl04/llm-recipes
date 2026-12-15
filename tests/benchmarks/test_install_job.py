from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState
from llm_recipes.benchmarks.installation import Tool
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Options, Problem, Reason, Step
from llm_recipes.infrastructure.processes import Result, installation_runner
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


@pytest.mark.parametrize("loss", ["stage", "publication", "nothing-started"])
def test_reconcile_distinguishes_lost_installation_from_pre_staging_exit(
    tmp_path: Path, case: Case, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    app = application(tmp_path, case)
    data = app.store.roots.data
    review = preview(app, case.request)
    key = approve(app, review, "installation")
    perform = Tool.perform

    def interrupt(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = case.run(argv, foreground=foreground)
        if loss == "nothing-started" or (loss == "stage" and "venv" in argv):
            raise RuntimeError("Interrupted installer")
        return result

    def lose(self: Tool, step: Step, intent: str, *, recover: bool) -> Options:
        result = perform(self, step, intent, recover=recover)
        if not recover:
            raise RuntimeError("Lost publication acknowledgment")
        return result

    monkeypatch.setattr(Tool, "perform", lose)
    pending = replace(app, tool_runner=interrupt).run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    if loss != "nothing-started":
        source = data / "betterbench" if loss == "publication" else next(data.glob("*.stage"))
        source.rename(tmp_path / "moved")
        next(data.glob("*.intent")).rename(tmp_path / "marker")
    calls = list(case.run.calls)
    case.source.rename(tmp_path / "removed-wheels")
    restarted = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    restarted = replace(restarted, tool_runner=case.run)

    result = restarted.operations().reconcile(key, pending.revision)

    assert case.run.calls == calls
    if loss == "nothing-started":
        assert result.state == JobState.FAILED
        return
    assert result.state == JobState.UNCERTAIN
    with pytest.raises(Problem) as blocked:
        restarted.jobs.submit(review, "second")
    assert blocked.value.reason == Reason.CONFLICT
    assert (tmp_path / "moved").is_dir()
    assert (tmp_path / "marker").is_file()


@pytest.mark.parametrize("cancel", [True, False])
def test_reconcile_keeps_claim_while_installer_process_owns_state(
    tmp_path: Path, case: Case, cancel: bool
) -> None:
    app = application(tmp_path, case)
    review = preview(app, case.request)
    key = approve(app, review, "installation")

    def interrupt(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if "venv" in argv:
            if cancel:
                app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
            raise RuntimeError("Worker interrupted")
        return case.run(argv, foreground=foreground)

    pending = replace(app, tool_runner=interrupt).run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    with installation_runner(app.store.roots.state, case.run):
        active = app.operations().reconcile(key, pending.revision)

        assert active.state == JobState.UNCERTAIN
        with pytest.raises(Problem) as blocked:
            app.jobs.submit(review, "second")
        assert blocked.value.reason == Reason.CONFLICT
    result = app.operations().reconcile(key, active.revision)
    assert result.state == (JobState.CANCELLED if cancel else JobState.FAILED)
    assert len(case.run.calls) == 1
    assert approve(app, review, "retry") != key


def test_install_refuses_dispatch_while_another_process_owns_state(
    tmp_path: Path, case: Case
) -> None:
    app = application(tmp_path, case)
    key = approve(app, preview(app, case.request), "install")

    with installation_runner(app.store.roots.state, case.run):
        result = app.run_worker(key, 1)

    assert result.state == JobState.UNCERTAIN
    assert not case.run.calls
    assert app.operations().reconcile(key, result.revision).state == JobState.FAILED


@pytest.mark.parametrize("change", ["initial", "after-preview"])
def test_install_refuses_admission_before_claim_when_state_is_not_private(
    tmp_path: Path, case: Case, change: str
) -> None:
    app = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    app = replace(app, tool_runner=case.run)
    state = app.store.roots.state
    state.mkdir(parents=True, mode=0o700)
    if change == "initial":
        state.chmod(0o750)
    app.store.initialize()
    assert app.store.roots.data.stat().st_mode & 0o777 == 0o700
    review = None
    if change == "after-preview":
        review = preview(app, case.request)
        state.chmod(0o750)

    if review is None:
        with pytest.raises(Problem) as blocked:
            preview(app, case.request)
    else:
        with pytest.raises(Problem) as blocked:
            approve(app, review, "unsafe")

    assert blocked.value.reason == Reason.BLOCKED
    assert "0700" in blocked.value.remedy
    assert not case.run.calls
    assert not app.jobs.recent()
    assert state.stat().st_mode & 0o777 == 0o750
    state.chmod(0o700)
    key = approve(app, preview(app, case.request), "safe")
    assert app.run_worker(key, 1).state == JobState.SUCCEEDED
