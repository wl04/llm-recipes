import asyncio
from dataclasses import replace
from pathlib import Path

from textual.widgets import Input, Static

from llm_recipes.application.contracts import JobState, Request, Workspace
from tests.instances.external import IMAGE, External
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_for_profile


def test_start_rechecks_profile_and_links_exact_instance_from_successful_job(
    tmp_path: Path,
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    app = ui(backend)
    expected = preview(backend, Request("instances.start", profile.id))
    effects = list(run.effects)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            assert app.screen.id == "details"
            await pilot.press("v")
            await settle(pilot)
            body = str(app.screen.query_one("#profile-facts", Static).content)
            assert "Preview only" in body
            assert str(dict(expected.facts)["argv"]) in body
            assert run.effects == effects
            await pilot.press("escape")
            await settle(pilot)
            assert await pilot.click("#shell-start")
            await settle(pilot)
            assert "127.0.0.1:5190" in rendered(app)
            assert IMAGE in str(app.screen.query_one("#review-summary", Static).content)
            assert run.effects == effects
            check_bar(app)
            assert await pilot.click("#review-start")
            await settle(pilot)
            (queued,) = [
                j for j in backend.jobs.recent() if j.review.operation == "instances.start"
            ]
            assert queued.review == expected
            assert queued.state == JobState.QUEUED
            assert backend.run_worker(queued.id, queued.revision).state == JobState.SUCCEEDED
            (instance,) = backend.observe(Workspace.INSTANCES).rows
            container = str(dict(instance.details)["container"])
            await pilot.press("j")
            await settle(pilot)
            assert app.screen.id == "job"
            assert container in str(app.screen.query_one("VerticalScroll Static", Static).content)
            assert await pilot.click("#job-instance")
            await settle(pilot)
            assert app.screen.id == "instance"
            assert "127.0.0.1:5190" in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen.id == "job"
            await pilot.press("escape", "escape")
            await settle(pilot)
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id

    asyncio.run(exercise())


def test_start_rejects_a_new_profile_revision_before_exposing_approval(tmp_path: Path) -> None:
    backend, profile = prepared(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await settle(pilot)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Different"))
            await pilot.press("g")
            await settle(pilot)
            assert "revision changed" in rendered(app)
            assert not app.screen.query_one("#review-start").display

    asyncio.run(exercise())
    assert not [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]


def test_edit_keeps_newer_settings_when_previous_preparation_finishes(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    key = approve(backend, preview(backend, Request("prepare", profile.id)), "earlier")
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            context = app.screen.query_one("#profile-context", Input)
            context.value = "2048"
            await settle(pilot)
            assert backend.run_worker(key, 1).state == JobState.SUCCEEDED
            await pilot.press("ctrl+p")
            assert app.screen.id == "help"
            await pilot.press("escape")
            await settle(pilot)
            assert context.value == "2048"
            await pilot.press("ctrl+s")
            await wait_for_profile(pilot, app, profile.id, revision=2)
            assert app.table.selected
            assert app.table.selected.revision == "2"
            assert "2048" in str(app.table.selected.details)
            assert "Prepared" not in app.table.selected.state

    asyncio.run(exercise())
    assert dict(backend.profiles().get(profile.id).effective)["context"] == 2048
