"""Use the production shell and real Jobs, but no Docker, GPU or benchmark process."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.results import Results
from tests.benchmarks.test_workflow import Child, install
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, ready, start
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_until


def shell(backend: Launcher) -> LauncherApp:
    def run(key: str, revision: int) -> None:
        backend.run_worker(key, revision)

    return LauncherApp(
        backend,
        operations=backend.operations(spawn=run),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        instances=backend.instances(),
        performance=backend.performance(),
        cleanup=backend.cleanup(),
    )


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_shell_opens_exact_report_from_borrowed_benchmark_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    external = External()
    backend, profile = prepared(tmp_path, external)
    instance = start(backend, profile)
    child = Child()
    install(monkeypatch, child)
    app = shell(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("k")
            await settle(pilot)
            assert app.screen.id == "benchmark"
            assert "Choose a target" in rendered(app)
            assert await pilot.click("#benchmark-target #label")
            await pilot.press("home", "down", "enter")
            assert "Borrow" in rendered(app)
            await pilot.press("escape")
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await settle(pilot)
            await pilot.press("k")
            await settle(pilot)
            assert await pilot.click("#benchmark-run")
            await settle(pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            assert app.screen.submission.review.target == instance.key
            text = rendered(app)
            assert "probe 3" in text
            assert "One request" in text
            assert "stays running" in text
            assert "local-api" in text
            check_bar(app)
            assert not child.calls
            assert await pilot.click("#review-benchmark")
            await wait_until(pilot, lambda: "View job" in rendered(app), "admitted benchmark job")
            await pilot.press("j")
            await settle(pilot)
            assert isinstance(app.screen, JobDetail)
            job = app.screen.job
            assert job
            assert job.state == JobState.SUCCEEDED
            assert "Results" in rendered(app)
            await pilot.press("t")
            await settle(pilot)
            screen = app.screen
            assert isinstance(screen, Results)
            assert screen.target
            assert screen.target.key == dict(job.progress[0].outputs)["report"]
            assert screen.target.revision == dict(job.progress[0].outputs)["proof"]
            assert "delay: 2 ms" in rendered(app)
            assert "Choose report" not in rendered(app)
            check_bar(app)
            for expected in ("job", "review", "benchmark"):
                await pilot.press("escape")
                await settle(pilot)
                assert app.screen.id == expected
            await pilot.press("escape")
            await settle(pilot)
            assert app.table.target
            assert app.table.target.key == instance.key
            await select_workspace(pilot, app, Workspace.JOBS)
            await settle(pilot)
            await pilot.press("ctrl+t")
            await settle(pilot)
            assert app.screen.id == "results"
            assert "Choose report" in rendered(app)

    asyncio.run(exercise())
    assert len(child.calls) == 1
    assert "stop" not in external.effects


def test_shell_reviews_functional_inference_separately_from_monitoring(tmp_path: Path) -> None:
    external = External()
    backend, profile = prepared(tmp_path, external)
    instance = start(backend, profile)
    requests = []

    def api(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        requests.append(path)
        return b'{"model":"local-api","choices":[{"message":{"role":"assistant","content":"ok"}}]}'

    backend = replace(backend, verifier=Verifier(api))
    app = shell(backend)
    before = backend.jobs.history()

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await settle(pilot)
            await pilot.press("z")
            await settle(pilot)
            assert app.screen.id == "monitor"
            assert "Host-wide" in rendered(app)
            assert backend.jobs.history() == before
            await pilot.press("escape")
            await settle(pilot)
            await pilot.press("h")
            await settle(pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == instance.key
            assert review.operation == "instances.verify"
            assert dict(review.facts)["request"] == "{}"
            assert "not a benchmark" in rendered(app)
            assert backend.jobs.history() == before
            assert not requests
            assert await pilot.click("#review-verify")
            await wait_until(
                pilot, lambda: "View job" in rendered(app), "admitted verification job"
            )

    asyncio.run(exercise())
    (job,) = [item for item in backend.jobs.history() if item not in before]
    assert job.review.operation == "instances.verify"
    assert job.state == JobState.SUCCEEDED
    assert requests == ["/v1/chat/completions"]
    assert "stop" not in external.effects


def test_shell_reviews_exact_history_scope_without_removing_records(tmp_path: Path) -> None:
    backend, _ = prepared(tmp_path, External())
    app = shell(backend)
    before = backend.jobs.history()

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await settle(pilot)
            await pilot.press("ctrl+g")
            await settle(pilot)
            assert app.screen.id == "manage"
            assert await pilot.click("#manage-items", offset=(1, 0))
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            assert app.screen.submission.review.steps[0].target == before[0].id
            text = rendered(app)
            assert "1 selected" in text
            assert "Reclaimable: 0 B" in text
            assert "Remove selected items" in text
            assert "cannot be undone" in " ".join(text.split())
            check_bar(app)
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen.id == "manage"

    asyncio.run(exercise())
    assert backend.jobs.history() == before


@pytest.mark.integration
def test_export_rejects_another_fingerprint_even_for_a_valid_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.benchmarks.test_workflow import workload
    from tests.instances.test_runtime import approve, preview

    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    install(monkeypatch, Child())
    key = approve(backend, preview(backend, workload(instance.key)), "report")
    backend.run_worker(key, 1)
    reports = backend.performance().reports
    (report,) = reports.list()
    stale = replace(report, label="changed")
    target = tmp_path / "export"

    with pytest.raises(Problem) as error:
        reports.export(report.id, target, expected=stale.fingerprint)

    assert error.value.reason == Reason.CHANGED
    assert not target.exists()
    assert backend.observe(Workspace.INSTANCES).rows[0].key == instance.key
