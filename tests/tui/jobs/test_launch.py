import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Static

from llm_recipes.application.contracts import Job, JobState, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.jobs.launch import observe_start
from tests.instances.external import External, Process
from tests.instances.test_lifecycle import prepared, ready
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action, select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_until


def uncertain_start(tmp_path: Path, run: External) -> tuple[Launcher, Job]:
    backend, profile = prepared(tmp_path, run)
    plan = preview(backend, Request("instances.start", profile.id))
    run.lost = "start"
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    assert job.state == JobState.UNCERTAIN
    return backend, job


@pytest.mark.parametrize("stage", ["before", "during"])
def test_check_outcome_reports_refusal_when_revision_changes_around_confirmation(
    tmp_path: Path, stage: str
) -> None:
    run = External()
    backend, job = uncertain_start(tmp_path, run)
    effects = list(run.effects)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await settle(pilot)
            if stage == "during":
                await pilot.press("e")
                await settle(pilot)
            changed = backend.operations().reconcile(job.id, job.revision)

            if stage == "before":
                await pilot.press("e")
            else:
                assert await pilot.click("#reconcile-confirm")
            await settle(pilot)

            assert app.screen.id == "job"
            assert "Job changed" in check_bar(app)
            assert "Check outcome…" not in rendered(app)
            assert backend.operations().inspect_job(job.id) == changed
            assert run.effects == effects

    asyncio.run(exercise())


def test_check_outcome_retains_claims_when_worker_or_bad_evidence_prevents_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, job = uncertain_start(tmp_path, run)
    effects = list(run.effects)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await settle(pilot)
            with backend.store.worker_lock(job.id) as acquired:
                assert acquired
                await pilot.press("e")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
                await settle(pilot)
                assert "Worker still owns" in check_bar(app)
                assert backend.operations().inspect_job(job.id) == job

            with monkeypatch.context() as patch:
                patch.setattr(Process, "inspect", lambda _: Result(0, "not-json"))
                await pilot.press("e")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
                await settle(pilot)
                assert "Outcome still unknown" in check_bar(app)
                assert "Check outcome…" in rendered(app)
                assert backend.operations().inspect_job(job.id).state == JobState.UNCERTAIN
            with pytest.raises(Problem) as refused:
                approve(backend, job.review, "another")
            assert refused.value.reason == Reason.CONFLICT
            assert run.effects == effects

    asyncio.run(exercise())


def test_check_outcome_queues_only_one_command_when_activated_again_during_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, job = uncertain_start(tmp_path, run)
    effects = list(run.effects)
    app = ui(backend)
    calls: list[tuple[str, int]] = []
    release = Event()
    reconcile = Controls.reconcile

    def delayed(self: Controls, job_id: str, revision: int) -> Job:
        calls.append((job_id, revision))
        assert release.wait(10)
        return reconcile(self, job_id, revision)

    monkeypatch.setattr(Controls, "reconcile", delayed)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("e", "e")
            await settle(pilot)
            try:
                await pilot.click("#reconcile-confirm", times=2)
                await wait_until(pilot, lambda: bool(calls), "pending check")
                await pilot.press("e", "r")
                await pilot.resize_terminal(60, 20)
                await pilot.press("e", "enter")
            finally:
                release.set()
            await wait_until(
                pilot,
                lambda: backend.operations().inspect_job(job.id).state == JobState.SUCCEEDED,
                "saved outcome",
            )
            await pilot.resize_terminal(120, 30)
            await wait_until(pilot, lambda: "Ready" in rendered(app), "restored launch")
            assert calls == [(job.id, job.revision)]
            assert run.effects == effects

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["revision", "attempt", "digest", "eligibility"])
def test_check_outcome_refuses_stale_approval_when_original_job_changes(
    tmp_path: Path, change: str
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    plan = preview(backend, Request("instances.start", profile.id))
    run.lost = "start"
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    target = Target(plan.store, job.id, "")
    commands = JobCommands(backend.operations())
    expected = {
        "revision": replace(job, revision=job.revision - 1),
        "attempt": replace(job, attempt=job.attempt + 1),
        "digest": replace(job, review=replace(plan, target="different")),
        "eligibility": replace(job, actions=()),
    }[change]

    with pytest.raises(Problem) as refused:
        commands.execute("reconcile", target, expected, False)

    assert refused.value.reason == Reason.CHANGED
    assert commands.inspect(target) == job


@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_reopen_start_polls_for_expected_model_after_job_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    advertised = Event()

    def api(port: int, path: str, body: bytes) -> bytes:
        if not advertised.is_set():
            raise Problem(Reason.UNAVAILABLE, "Still starting")
        return ready(port, path, body)

    run = External()
    backend, profile = prepared(tmp_path, run)
    backend = replace(backend, verifier=Verifier(api))
    plan = preview(backend, Request("instances.start", profile.id))
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    assert job.state == JobState.SUCCEEDED
    container = str(dict(job.progress[0].outputs)["container"])
    effects = list(run.effects)
    app = ui(backend)
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert app.commands is not None
            target = Target(plan.store, job.id, "")
            await app.push_screen(JobDetail(app.reads, app.commands, target, False))
            await settle(pilot)

            screen = check_bar(app)
            assert "Starting" in screen
            assert "Ready" not in screen
            assert "Expected model advertised" in screen
            assert "Not yet" in screen
            assert "View instance" in screen
            assert not app.screen.query_one("#job-instance").has_class("-recommended")
            assert "Inference verification Unknown" in " ".join(screen.split())
            advertised.set()
            await wait_until(pilot, lambda: "Ready" in rendered(app), "expected model")
            screen = check_bar(app)
            assert "Expected model advertised: local-api" in screen
            assert "http://127.0.0.1:5190/v1" in screen
            assert "Inference verification Unknown" in " ".join(screen.split())
            assert container in str(app.screen.query_one("VerticalScroll Static", Static).content)
            for width, height in [(120, 30), (160, 45), (80, 24)]:
                await pilot.resize_terminal(width, height)
                screen = check_bar(app)
                assert "Recommended: View instance" in screen
                assert "Expected model advertised: local-api" in screen
                assert "View instance" in screen
                frames = tmp_path / f"{width}x{height}"
                frames.mkdir()
                capture_frame(app, frames, mode, "L04", "Back", "View instance", "Ready")
                assert app.focused is app.screen.query_one("#job-back")
            assert run.effects == effects

    asyncio.run(exercise())


def test_start_shows_only_the_reconciled_launch_after_a_lost_reply(tmp_path: Path) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    plan = preview(backend, Request("instances.start", profile.id))
    job_id = approve(backend, plan, "start")
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert app.commands is not None
            target = Target(plan.store, job_id, "")
            await app.push_screen(JobDetail(app.reads, app.commands, target, False))
            await settle(pilot)
            queued = check_bar(app)
            assert "Waiting to start Local" in queued
            assert "5190" in queued
            assert "View instance" not in queued
            run.lost = "start"
            pending = backend.run_worker(job_id, 1)
            assert pending.state == JobState.UNCERTAIN
            effects = list(run.effects)
            await activate_action(pilot, app, "job.refresh")
            await settle(pilot)

            uncertain = check_bar(app)
            assert "Needs a check" in uncertain
            assert "Do not repeat Start" in uncertain
            assert "View instance" not in uncertain
            await activate_action(pilot, app, "job.reconcile")
            await settle(pilot)
            assert await pilot.click("#reconcile-confirm")
            await settle(pilot)

            screen = check_bar(app)
            assert "Ready" in screen
            assert "View instance" in screen
            assert run.effects == effects

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_return_to_job_refuses_replaced_instance_after_viewing_model_mismatch(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    backend = replace(backend, verifier=Verifier(lambda *_: b'{"data":[{"id":"other"}]}'))
    plan = preview(backend, Request("instances.start", profile.id))
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    container = str(dict(job.progress[0].outputs)["container"])
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            assert app.commands is not None
            target = Target(plan.store, job.id, "")
            await app.push_screen(JobDetail(app.reads, app.commands, target, False))
            await settle(pilot)
            mismatch = check_bar(app)
            assert "Model mismatch" in mismatch
            assert "Expected model not confirmed: local-api" in mismatch
            assert "Ready" not in mismatch
            assert not app.screen.query_one("#job-instance").has_class("-recommended")
            assert "Container Running" in " ".join(mismatch.split())
            if size[0] == 80:
                await pilot.press("v")
            else:
                assert await pilot.click("#job-instance")
            await settle(pilot)
            assert app.screen.id == "instance"
            assert "Model mismatch" in rendered(app)
            run.processes[container].id = "f" * 64

            await pilot.press("escape")
            await settle(pilot)

            assert app.screen.id == "job"
            screen = check_bar(app)
            assert "Instance not confirmed" in screen
            assert "View instance" not in screen
            assert "Ready" not in screen
            await pilot.press("v")
            assert app.screen.id == "job"

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "changed", ["step", "served_id", "daemon", "service", "store", "duplicate"]
)
def test_observe_start_withholds_launch_when_journal_identity_is_inconsistent(
    tmp_path: Path, changed: str
) -> None:
    backend, profile = prepared(tmp_path, External())
    plan = preview(backend, Request("instances.start", profile.id))
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    commands = JobCommands(backend.operations(), launches=(backend, backend.instances()))
    if changed == "step":
        review = replace(plan, steps=(replace(plan.steps[0], target="another-profile"),))
        job = replace(job, review=review)
    elif changed == "store":
        job = replace(job, review=replace(plan, store="another-store"))
    elif changed in {"served_id", "daemon", "service"}:
        facts = dict(plan.facts)
        facts[changed] = "another-value"
        job = replace(job, review=replace(plan, facts=tuple(facts.items())))
    else:
        (progress,) = job.progress
        outputs = (("container", "a" * 64), *progress.outputs)
        job = replace(job, progress=(replace(progress, outputs=outputs),))

    observed = observe_start(job, commands)

    assert observed.state == "Unconfirmed"
    assert observed.launch is None
    assert not observed.poll


def test_observe_start_preserves_mixed_inference_when_verification_receipts_disagree(
    tmp_path: Path,
) -> None:
    backend, profile = prepared(tmp_path, External())
    plan = preview(backend, Request("instances.start", profile.id))
    job = backend.run_worker(approve(backend, plan, "start"), 1)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api", content="")
    backend = replace(backend, verifier=Verifier(api))
    commands = JobCommands(backend.operations(), launches=(backend, backend.instances()))
    launch = observe_start(job, commands).launch
    assert launch is not None
    _, row = launch.inspect(backend)
    verify = Request("instances.verify", row.key)

    backend.run_worker(approve(backend, preview(backend, verify), "failed"), 1)
    failed = observe_start(job, commands)
    api.content = "ready"
    backend.run_worker(approve(backend, preview(backend, verify), "passed"), 1)
    mixed = observe_start(job, commands)
    api.listing = b'{"data":[]}'
    historical = observe_start(job, commands)

    assert ("Inference verification", "Failed") in failed.rows
    assert ("Inference verification", "Mixed") in mixed.rows
    assert ("Inference verification", "Unknown (previous: Mixed)") in historical.rows
    assert sum(bool(body) for _, _, body in api.requests) == 2
