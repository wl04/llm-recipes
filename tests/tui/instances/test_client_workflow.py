import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Static

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from tests.instances.external import External
from tests.instances.test_clients import bound
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_reuse import EngineHost
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import activate, interface, settle
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_until


def test_jobs_resume_same_pi_edit_when_detached_access_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = EngineHost(cached=True)
    backend, profile = prepared(tmp_path, run)
    instance = start(backend, profile)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    review = preview(backend, Request("clients.pi", instance.key))
    key = approve(backend, review, "pi")

    def denied(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if argv[0] == "/usr/bin/sudo":
            return Result(1, err="sudo: a password is required")
        return run(argv, foreground=foreground)

    detached = replace(backend, docker=replace(backend.docker, run=denied))
    with pytest.raises(Problem) as refusal:
        detached.run_worker(key, 1)
    assert refusal.value.reason == Reason.INTERACTIVE
    assert backend.jobs.inspect_job(key).state == JobState.QUEUED
    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    ui = LauncherApp(
        backend,
        operations=backend.operations(),
        run_here=backend.run_docker_job_here,
        check_access=backend.check_docker_job_access,
    )

    async def exercise() -> None:
        async with ui.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, ui, Workspace.JOBS)
            await activate(pilot, False, "", "enter")
            await activate(pilot, True, "#job-check_access")
            assert "Run in this session" in rendered(ui)
            assert "--foreground" not in rendered(ui)
            assert not path.exists()
            await activate(pilot, True, "#job-run_here")
            await wait_until(pilot, lambda: "Succeeded" in rendered(ui), "Pi job success")

    asyncio.run(exercise())
    assert "docker" in review.steps[0].access
    assert set(json.loads(path.read_bytes())["providers"]) == {"llm-recipes-5190"}
    (finished,) = [job for job in backend.jobs.recent() if job.review.operation == "clients.pi"]
    assert (finished.id, finished.state) == (key, JobState.SUCCEEDED)
    receipt = backend.jobs.inspect_submission("pi")
    assert receipt is not None
    assert (receipt.job_id, receipt.digest) == (key, review.digest)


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
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await activate(pilot, True, "#shell-connect")
            await activate(pilot, True, "#connect-pi")
            summary = str(ui.screen.query_one("#review-summary", Static).content)
            assert "llm-recipes-5190" in summary
            assert "local-api" in summary
            assert ui.focused is ui.screen.query_one("#review-back")
            await activate(pilot, False, "", "enter")
            assert ui.screen.id == "connect"
            assert not path.exists()
            assert not any(job.review.operation == "clients.pi" for job in backend.jobs.recent())
            await activate(pilot, False, "", "p")
            assert ui.screen.id == "review"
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
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await activate(pilot, True, "#shell-endpoints")
            await activate(pilot, True, "#endpoints-rebind")
            await pilot.press("enter")
            await settle(pilot)
            summary = str(ui.screen.query_one("#review-summary", Static).content)
            assert "4096" in summary
            assert "llm-recipes-5190" in summary
            assert "docker" in summary

            await activate(pilot, True, "#review-rebind")
            finish(backend, "endpoints.rebind")
            provider = json.loads(path.read_bytes())["providers"]["llm-recipes-5190"]
            assert provider["models"][0]["contextWindow"] == 4096
            backend.profiles().remove(profile.id, 2)
            await activate(pilot, True, "#review-back")
            await activate(pilot, True, "#endpoints-release")
            release = str(ui.screen.query_one("#review-summary", Static).content)
            assert "client-write" in release
            assert "docker" not in release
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
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await activate(pilot, False, "", "c")
            body = ui.screen.query_one("#connection-values", Static)
            assert "Pi unmanaged: use discovery" in rendered(ui)
            assert "curl -q" not in str(body.content)
            await activate(pilot, False, "", "e")
            assert "curl -q" in str(body.content)
            assert "tools: unknown" in str(body.content)
            assert not (tmp_path / ".pi/agent/models.json").exists()
            (tmp_path / ".pi/agent").mkdir(mode=0o700, parents=True)
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            finish(backend, "clients.pi")

        reopened = interface(backend)
        async with reopened.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, reopened, Workspace.INSTANCES)
            await activate(pilot, False, "", "c")
            assert "Pi managed" in rendered(reopened)
            assert "Pi unmanaged" not in rendered(reopened)
            assert not reopened.screen.query_one("#connect-pi").display

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_connect_returns_to_same_managed_service_after_pi_receipt(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    (original,) = backend.observe(Workspace.INSTANCES).rows
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await activate(pilot, size == (80, 24), "#shell-connect", "c")
            connect = ui.screen
            assert "Pi unmanaged" in rendered(ui)
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            finish(backend, "clients.pi")
            await activate(pilot, False, "", "r")
            assert "Pi configured" in rendered(ui)
            (current,) = backend.observe(Workspace.INSTANCES).rows
            assert current.key == original.key == instance.key
            assert current.revision != original.revision
            pi_bytes = path.read_bytes()
            jobs = backend.jobs.recent()

            await activate(pilot, size == (80, 24), "#review-back", "escape")

            assert ui.screen is connect
            screen = rendered(ui)
            assert "Pi managed: a launcher binding reserves this endpoint." in screen
            assert "http://127.0.0.1:5190/v1" in screen
            assert "local-api" in screen
            assert "Read only" in screen
            assert not ui.screen.query_one("#connect-pi").display
            assert path.read_bytes() == pi_bytes
            assert backend.jobs.recent() == jobs

    asyncio.run(exercise())


def test_connect_uses_current_pi_revision_after_stale_approval_is_refused(tmp_path: Path) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    endpoints = Endpoints(backend.store)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    (original,) = backend.observe(Workspace.INSTANCES).rows
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await activate(pilot, False, "", "c")
            await activate(pilot, True, "#connect-pi")
            (endpoint,) = endpoints.list()
            token = endpoints.edit(
                endpoint.port, endpoint.service, "llm-recipes-5190", "", "unapplied"
            )
            endpoints.confirm(endpoint.port, token, "")
            (current,) = backend.observe(Workspace.INSTANCES).rows
            assert current.revision != original.revision

            await activate(pilot, True, "#review-pi")

            assert "Not admitted" in rendered(ui)
            assert not any(job.review.operation == "clients.pi" for job in backend.jobs.recent())
            assert not path.exists()

            await activate(pilot, False, "", "escape")
            assert "Pi unmanaged" in rendered(ui)
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")

            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "clients.pi"]
            assert job.state == JobState.QUEUED
            assert job.review.target == instance.key
            assert dict(job.review.facts)["revision"] == current.revision
            assert not path.exists()

    asyncio.run(exercise())
