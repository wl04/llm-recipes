import asyncio
import json
from dataclasses import replace
from pathlib import Path

from textual.widgets import Static

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.bootstrap import Launcher
from tests.instances.external import External
from tests.instances.test_clients import bound
from tests.instances.test_lifecycle import prepared, start
from tests.tui.instances.test_managed import activate, interface, settle


def finish(app: Launcher, operation: str) -> None:
    (job,) = [job for job in app.jobs.recent() if job.review.operation == operation]
    assert job.state == JobState.QUEUED
    outcome = app.run_worker(job.id, job.revision)
    assert outcome.state == JobState.SUCCEEDED, outcome.progress


def test_pi_requires_new_review_for_file_drift_on_real_instance(tmp_path: Path) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await activate(pilot, False, "", "alt+4")
            await activate(pilot, True, "#shell-connect")
            await activate(pilot, True, "#connect-pi")
            summary = str(ui.screen.query_one("#review-summary", Static).content)
            assert "llm-recipes-5190" in summary
            assert "local-api" in summary
            assert not path.exists()
            path.write_text('{"providers":{"keep":{"apiKey":"private-example"}}}')
            path.chmod(0o600)
            original = path.read_bytes()

            await activate(pilot, True, "#review-pi")

            assert not any(j.review.operation == "clients.pi" for j in backend.jobs.recent())
            assert path.read_bytes() == original
            assert ui.screen.query_one("#review-changes").display
            await activate(pilot, True, "#review-changes")
            assert "private-example" not in str(
                ui.screen.query_one("#review-summary", Static).content
            )
            await activate(pilot, True, "#review-pi")
            finish(backend, "clients.pi")
            assert set(json.loads(path.read_bytes())["providers"]) == {"keep", "llm-recipes-5190"}

    asyncio.run(exercise())


def test_rebind_and_release_use_reservation_after_stop_and_profile_removal(tmp_path: Path) -> None:
    backend, profile, path = bound(tmp_path)
    backend.profiles().edit(profile.id, 1, replace(profile.draft, settings=(("context", 4096),)))
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(120, 30)) as pilot:
            await activate(pilot, False, "", "alt+4")
            await activate(pilot, True, "#shell-endpoints")
            await activate(pilot, True, "#endpoints-rebind")
            await pilot.press("enter")
            await settle(pilot)
            summary = str(ui.screen.query_one("#review-summary", Static).content)
            assert "4096" in summary
            assert "llm-recipes-5190" in summary

            await activate(pilot, True, "#review-rebind")
            finish(backend, "endpoints.rebind")
            provider = json.loads(path.read_bytes())["providers"]["llm-recipes-5190"]
            assert provider["models"][0]["contextWindow"] == 4096
            backend.profiles().remove(profile.id, 2)
            await activate(pilot, True, "#review-back")
            await activate(pilot, True, "#endpoints-release")
            await activate(pilot, True, "#review-release")
            finish(backend, "endpoints.release")

            assert not backend.observe(Workspace.INSTANCES, "endpoints").rows
            assert set(json.loads(path.read_bytes())["providers"]) == {"unrelated"}

    asyncio.run(exercise())


def test_connect_shows_management_independently_of_provider_edit_availability(
    tmp_path: Path,
) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)

    async def exercise() -> None:
        ui = interface(backend)
        async with ui.run_test(size=(80, 24)) as pilot:
            await activate(pilot, False, "", "alt+4")
            await activate(pilot, False, "", "c")
            body = ui.screen.query_one("#connection-values", Static)
            assert "Pi unmanaged: use discovery" in str(body.content)
            (tmp_path / ".pi/agent").mkdir(mode=0o700, parents=True)
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            finish(backend, "clients.pi")

        reopened = interface(backend)
        async with reopened.run_test(size=(80, 24)) as pilot:
            await activate(pilot, False, "", "alt+4")
            await activate(pilot, False, "", "c")
            body = reopened.screen.query_one("#connection-values", Static)
            assert "Pi managed" in str(body.content)
            assert "Pi unmanaged" not in str(body.content)
            assert not reopened.screen.query_one("#connect-pi").display

    asyncio.run(exercise())
