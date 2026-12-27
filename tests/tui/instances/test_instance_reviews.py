"""Exercise the mounted decisions and journal-backed outcomes with isolated services."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.pilot import Pilot

from llm_recipes.application.contracts import JobState, Request, Snapshot, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.app import LauncherApp
from tests.instances.external import External
from tests.instances.test_lifecycle import ready
from tests.instances.test_reuse import EngineHost
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API
from tests.tui.instances.test_managed import activate, launch_then_edit_profile, settle
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until


def queued(backend: Launcher) -> LauncherApp:
    return LauncherApp(
        backend,
        instances=backend.instances(),
        operations=backend.operations(spawn=lambda *_: None),
        performance=backend.performance(),
    )


async def finish(
    backend: Launcher, pilot: Pilot[None], operation: str, state: JobState = JobState.SUCCEEDED
) -> None:
    await wait_until(pilot, lambda: "Queued" in rendered(pilot.app), f"queued {operation} progress")
    (job,) = [item for item in backend.jobs.recent() if item.review.operation == operation]
    assert job.state == JobState.QUEUED
    assert job.id in rendered(pilot.app)
    result = backend.run_worker(job.id, job.revision)
    assert result.state == state, result.progress
    await activate(pilot, False, "", "r")


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("passes", [True, False])
def test_verify_reports_only_observed_inference_after_explicit_approval(
    tmp_path: Path, size: tuple[int, int], passes: bool
) -> None:
    run = External()
    backend, instance, _ = launch_then_edit_profile(tmp_path, run)
    api = API(model="local-api" if passes else "other-model")

    def probe(port: int, path: str, body: bytes) -> bytes:
        return api(port, path, body) if body else ready(port, path, body)

    backend = replace(backend, verifier=Verifier(probe))
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "h")

            review = check_bar(ui)
            assert ui.focused is ui.screen.query_one("#review-back")
            assert "one fixed local text request to local-api" in review
            assert "Stop and Benchmark must wait" in review
            assert "image input, tools or streaming" in review
            assert "Access: Docker, loopback, GPU" in review
            assert "new-id" not in review
            await activate(pilot, False, "", "s")
            details = rendered(ui)
            assert instance.container in details
            assert 'identity_check: "GET /v1/models"' in details
            assert 'method: "POST"' in details
            if size == (80, 24):
                await activate(pilot, False, "", "down", "down", "down", "down")
                details = rendered(ui)
            assert 'path: "/v1/chat/completions"' in details
            assert 'prompt: "Reply with one word: ready."' in details
            assert "stream: false" in details
            assert "max_tokens: 128" in details
            assert not ui.screen.query_one("#review-verify").display
            await activate(pilot, False, "", "escape")
            assert ui.focused is ui.screen.query_one("#review-back")
            assert not api.requests
            assert not any(
                job.review.operation == "instances.verify" for job in backend.jobs.recent()
            )
            await activate(pilot, size == (80, 24), "#review-verify", "tab", "enter")
            assert "Inference passed" not in rendered(ui)
            assert not api.requests
            expected = JobState.SUCCEEDED if passes else JobState.FAILED
            await finish(backend, pilot, "instances.verify", expected)

            result = check_bar(ui)
            assert "View job" in result
            assert "local-api" in result
            if passes:
                assert "Inference passed" in result
                assert "Text received" in result
                assert "Not requested" in result
            else:
                assert "Verification failed" in result
                assert "Inference passed" not in result
                assert "Text received" not in result
            await activate(pilot, False, "", "escape")
            assert ui.table.selected
            assert ui.table.selected.key == instance.key

    asyncio.run(exercise())
    ((port, path, body),) = api.requests
    assert (port, path) == (5190, "/v1/chat/completions")
    assert json.loads(body) == {
        "model": "local-api",
        "messages": [{"role": "user", "content": "Reply with one word: ready."}],
        "stream": False,
        "max_tokens": 128,
    }
    assert run.processes[instance.container].status == "running"
    assert "stop" not in run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_instance_details_labels_verification_historical_when_served_model_changes(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend, instance, _ = launch_then_edit_profile(tmp_path, run)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    backend = replace(backend, verifier=Verifier(api))
    verify = Request("instances.verify", instance.key)
    job = backend.run_worker(approve(backend, preview(backend, verify), "verified"), 1)
    assert job.state == JobState.SUCCEEDED
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "i")
            await wait_until(
                pilot, lambda: "Inference verification: Passed" in rendered(ui), "verified instance"
            )
            assert "Advertised API model ID: local-api" in rendered(ui)

            api.listing = b'{"data":[{"id":"unexpected-model"}]}'
            await activate(pilot, False, "", "r")
            await wait_until(pilot, lambda: "Model mismatch" in rendered(ui), "mismatched model")

            mismatch = check_bar(ui)
            assert "Configured model ID: local-api (not advertised)" in mismatch
            assert "Inference verification: Unknown (previous: Passed)" in mismatch
            assert "Inference verification: Passed" not in mismatch
            assert "unexpected-model" not in mismatch

    asyncio.run(exercise())
    (row,) = backend.observe(Workspace.INSTANCES).rows
    assert (row.key, dict(row.details)["container"]) == (instance.key, instance.container)
    assert len([body for _, _, body in api.requests if body]) == 1


@pytest.mark.parametrize("size", PRINCIPAL)
def test_stop_shows_retained_port_after_confirmed_pi_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend, instance, _ = launch_then_edit_profile(tmp_path, run)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "c")
            await activate(pilot, True, "#connect-pi")
            review = check_bar(ui)
            assert "Set Pi provider llm-recipes-5190" in review
            assert "http://127.0.0.1:5190/v1" in review
            assert "local-api" in review
            assert "Other providers" in review
            assert "Access: Docker, loopback, private backup, client write" in review
            assert ui.focused is ui.screen.query_one("#review-back")
            await activate(pilot, False, "", "enter")
            assert ui.screen.id == "connect"
            assert not path.exists()
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            assert "Pi configured" not in rendered(ui)
            await finish(backend, pilot, "clients.pi")
            assert "Pi configured" in check_bar(ui)
            release = Event()
            observe = Launcher.observe

            def delayed(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
                assert release.wait(5)
                return observe(launcher, scope, subject)

            monkeypatch.setattr(Launcher, "observe", delayed)
            try:
                await pilot.press("escape")
                assert ui.screen.id == "connect"
                checking = rendered(ui)
                for stale in (
                    "Ready",
                    "Pi unmanaged",
                    "No client configuration",
                    "Review Pi setup",
                ):
                    assert stale not in checking
                assert "Checking" in checking
                await pilot.press("p")
                assert ui.screen.id == "connect"
            finally:
                release.set()
            await settle(pilot)
            await activate(pilot, False, "", "escape")
            await activate(pilot, False, "", "s")

            decision = check_bar(ui)
            assert "Requests to local-api will be interrupted" in decision
            assert "Port 5190 stays reserved" in decision
            assert "Back keeps the instance running" in decision
            assert ui.focused is ui.screen.query_one("#review-back")
            assert "stop" not in run.effects
            await activate(pilot, False, "", "tab", "enter")
            assert "exit confirmed" not in rendered(ui)
            await finish(backend, pilot, "instances.stop")

            outcome = check_bar(ui)
            assert "Local stopped" in outcome
            assert "Port 5190 stays reserved" in outcome
            assert "free" not in outcome
            assert "View job" in outcome
            await activate(pilot, False, "", "escape")
            assert ui.table.selected is None

    asyncio.run(exercise())
    assert run.processes[instance.container].status == "exited"
    assert len(backend.observe(Workspace.INSTANCES, "endpoints").rows) == 1


def test_stop_withholds_confirmation_when_container_exit_is_uncertain(tmp_path: Path) -> None:
    run = External()
    backend, instance, _ = launch_then_edit_profile(tmp_path, run)
    run.lost = "stop"
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "s")
            assert "No managed reservation observed on port 5190" in check_bar(ui)
            await activate(pilot, True, "#review-stop")
            await finish(backend, pilot, "instances.stop", JobState.UNCERTAIN)

            result = check_bar(ui)
            assert "Effects uncertain" in result
            assert "Cannot confirm the original stop" in result
            assert "reconcile before retry" in result
            assert "Local stopped" not in result
            assert "free" not in result
            await activate(pilot, False, "", "s")
            assert "Submission" in check_bar(ui)
            await activate(pilot, False, "", "escape")
            assert "Effects uncertain" in check_bar(ui)
            await activate(pilot, False, "", "escape")

    asyncio.run(exercise())
    assert run.processes[instance.container].status == "exited"
    assert run.effects.count("stop") == 1


def test_configure_pi_requests_reconciliation_when_publication_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _, _ = launch_then_edit_profile(tmp_path, External())
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    ui = queued(backend)

    def interrupt(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        raise OSError("private-example")

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "c")
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            with monkeypatch.context() as patch:
                patch.setattr(os, "replace", interrupt)
                await finish(backend, pilot, "clients.pi", JobState.UNCERTAIN)

            result = check_bar(ui)
            assert "Reconcile the pending Pi binding" in result
            assert "Pi configured" not in result
            assert "private-example" not in result
            await activate(pilot, False, "", "escape")
            assert ui.screen.id == "connect"

    asyncio.run(exercise())
    assert not path.exists()


def test_verify_withholds_approval_when_review_names_a_different_model(tmp_path: Path) -> None:
    backend, _, _ = launch_then_edit_profile(tmp_path, External())
    operations = backend.operations(spawn=lambda *_: None)

    def wrong_model(request: Request) -> Review:
        plan = operations.plan(request)
        facts = dict(plan.facts)
        facts["served_id"] = "replacement"
        return replace(plan, facts=tuple(facts.items()))

    ui = LauncherApp(
        backend,
        instances=backend.instances(),
        operations=replace(operations, plan=wrong_model),
        performance=backend.performance(),
    )

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "h")

            assert "Review scope changed" in check_bar(ui)
            assert not ui.screen.query_one("#review-verify").display
            assert ui.focused is ui.screen.query_one("#review-back")

    asyncio.run(exercise())


def test_verify_shows_running_job_until_text_response_is_checked(tmp_path: Path) -> None:
    backend, _, _ = launch_then_edit_profile(tmp_path, External())
    started, release = Event(), Event()
    api = API(model="local-api")

    def probe(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        started.set()
        assert release.wait(5)
        return api(port, path, body)

    backend = replace(backend, verifier=Verifier(probe))
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "h", "tab", "enter")
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.verify"]
            async with asyncio.TaskGroup() as group:
                group.create_task(asyncio.to_thread(backend.run_worker, job.id, job.revision))
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    await activate(pilot, False, "", "r")
                    progress = check_bar(ui)
                    assert "Running" in progress
                    assert "Back hides progress" in progress
                    assert "Inference passed" not in progress
                    await activate(pilot, False, "", "s")
                    assert "Running" in check_bar(ui)
                finally:
                    release.set()
            await activate(pilot, False, "", "r")
            details = check_bar(ui)
            assert "Read only. Back returns to progress." in details
            assert "Passed" in details
            assert "Running" not in details
            await activate(pilot, False, "", "escape")
            assert "Inference passed" in check_bar(ui)

    asyncio.run(exercise())


@pytest.mark.parametrize(("cached", "route"), [(False, "direct"), (True, "cached sudo")])
def test_stop_shows_reviewed_docker_route_before_approval(
    tmp_path: Path, cached: bool, route: str
) -> None:
    run = EngineHost()
    backend, _, _ = launch_then_edit_profile(tmp_path, run)
    run.cached = cached
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "s")

            assert f"Access: Docker, {route}" in check_bar(ui)
            assert ui.focused is ui.screen.query_one("#review-back")
            assert "stop" not in run.effects

    asyncio.run(exercise())


def test_stop_discloses_interruption_when_exited_container_restarts(tmp_path: Path) -> None:
    run = External()
    backend, instance, _ = launch_then_edit_profile(tmp_path, run)
    process = run.processes[instance.container]
    process.status = "exited"
    ui = queued(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "", "s")
            process.status = "running"

            assert "Requests to local-api will be interrupted" in check_bar(ui)
            await activate(pilot, False, "", "tab", "enter")
            await finish(backend, pilot, "instances.stop")
            assert run.effects.count("stop") == 1
            assert process.status == "exited"

    asyncio.run(exercise())
