"""Exercise the reviewed lifetime through Profiles, Jobs and Results."""

import asyncio
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes.application.contracts import JobState
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.results import Results
from tests.benchmarks.test_workflow import Child, install
from tests.instances.external import DEVICE, External
from tests.instances.test_lifecycle import prepared, start
from tests.tui.instances.test_managed import activate, settle
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.test_performance import shell
from tests.tui.waits import wait_until


async def select_service(app: LauncherApp, pilot: Pilot[None], pointer: bool) -> None:
    if pointer:
        assert await pilot.click("#shell-more")
        menu = app.screen.query_one(OptionList)
        assert await pilot.click(menu, offset=(2, menu.get_option_index("shell.benchmark")))
    else:
        await pilot.press("k")
    await settle(pilot)
    assert "Choose a target" in rendered(app)
    if pointer:
        assert await pilot.click("#benchmark-target #label")
        assert await pilot.click("#benchmark-target OptionList", offset=(2, 1))
    else:
        await pilot.press("tab", "tab", "enter", "home", "down", "enter")
    await settle(pilot)
    assert "Review benchmark…" in rendered(app)
    target = app.screen.query_one("#benchmark-target")
    assert app.focused is target
    await pilot.press("?", "ctrl+s")
    assert app.screen.id == "help"
    await pilot.press("escape")
    await settle(pilot)
    assert app.screen.id == "benchmark"
    assert app.focused is target


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
@pytest.mark.parametrize("scope", ["borrowed", "temporary"])
def test_profile_benchmark_stops_only_its_own_service_on_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    pointer: bool,
    scope: str,
) -> None:
    external = External()
    backend, profile = prepared(tmp_path, external)
    instance = start(backend, profile) if scope == "borrowed" else None
    endpoints = Endpoints(backend.store)
    before = backend.jobs.recent()
    effects = external.effects.copy()

    def cancel_during_dispatch() -> None:
        (job,) = [j for j in backend.jobs.recent() if j.review.operation == "benchmark"]
        assert job.state == JobState.RUNNING
        backend.jobs.cancel(job.id, job.revision)
        if instance:
            (active,) = endpoints.list()
            assert active.identity == instance
            assert active.consumers == ("benchmark",)
            with pytest.raises(Problem) as blocked:
                endpoints.begin_stop(active.port, instance)
            assert blocked.value.reason == Reason.BLOCKED
        else:
            assert external.effects == [*effects, "create", "start"]

    child = Child(during=cancel_during_dispatch)
    install(monkeypatch, child)
    app = shell(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            action = "Connect" if instance else "Start"
            await wait_until(pilot, lambda: f"Enter {action}" in rendered(app), "profile decision")
            origin = app.table.target
            assert origin
            assert origin.key == profile.id
            await select_service(app, pilot, pointer)
            await activate(pilot, pointer, "#benchmark-run", "ctrl+s")
            assert isinstance(app.screen, ReviewScreen)
            assert app.focused is app.screen.query_one("#review-back")
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == profile.id
            assert dict(review.facts)["scope"] == scope
            text = rendered(app)
            assert "Run benchmark" in text
            assert "Model: local-api" in text
            if instance:
                assert dict(review.facts)["instance"] == instance.key
                assert f"{instance.key[:12]} stays running" in text
                assert "teardown" not in review.steps[0].access
            else:
                assert "Temporary GPU service" in text
                assert "Benchmark owns startup and teardown" in text
                assert {DEVICE.claim, "port:5190"}.issubset(review.claims)
            check_bar(app)
            assert backend.jobs.recent() == before
            assert external.effects == effects
            assert not child.calls

            await activate(pilot, pointer, "#review-benchmark", "tab", "enter")
            await wait_until(pilot, lambda: "View job" in rendered(app), "admitted benchmark job")
            await activate(pilot, pointer, "#review-job", "j")
            detail = app.screen
            assert isinstance(detail, JobDetail)
            job = detail.job
            assert job
            assert job.review == review
            assert job.state == JobState.CANCELLED
            assert "Cancelled" in rendered(app)
            assert "Results…" in rendered(app)
            outputs = dict(job.progress[0].outputs)
            assert outputs["outcome"] == "cancelled"

            await activate(pilot, pointer, "#job-results", "t")
            results = app.screen
            assert isinstance(results, Results)
            assert results.target
            assert results.target.key == outputs["report"]
            assert results.target.revision == outputs["proof"]
            text = rendered(app)
            assert "probe 3 / preset: tiny / cancelled" in text
            assert "Requested: ping / Completed: none" in text
            assert "Failures: unavailable" in text
            assert "Metrics unavailable" in text
            assert f"Scope: {scope}" in text
            check_bar(app)
            await activate(pilot, pointer, "#results-back", "escape")
            assert app.screen is detail
            await activate(pilot, pointer, "#job-back", "escape")
            assert app.screen is not detail
            assert app.screen.id == "review"
            await activate(pilot, pointer, "#review-back", "escape")
            assert app.screen.id == "benchmark"
            await activate(pilot, pointer, "#benchmark-back", "escape")
            assert app.table.target == origin
            assert app.focused is app.table or app.focused is app.query_one("#shell-more")

    asyncio.run(exercise())
    assert child.calls == [("/probe", "http://127.0.0.1:5190/v1")]
    assert backend.profiles().get(profile.id) == profile
    if instance:
        assert external.effects == effects
        assert external.processes[instance.container].status == "running"
        (endpoint,) = endpoints.list()
        assert endpoint.identity == instance
        assert not endpoint.leases
    else:
        assert external.effects == [*effects, "create", "start", "stop"]
        assert all(process.status == "exited" for process in external.processes.values())
        assert not endpoints.list()
