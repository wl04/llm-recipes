import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Static

from llm_recipes.application.contracts import Job, JobState, Receipt, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.workspaces.instances.details import InstanceDetails
from scripts.ui_preview import SIZES
from tests.instances.external import DEVICE, IMAGE, External, Hardware, Process
from tests.instances.test_lifecycle import prepared, ready
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action, select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.reviews.test_proposal_c import caption_cell, reference_palette
from tests.tui.reviews.visual_report import MODES
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.parametrize("size", PRINCIPAL)
def test_start_rechecks_profile_and_links_exact_instance_from_successful_job(
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    backend = replace(backend, verifier=Verifier(api))
    app = ui(backend)
    assert app.commands is not None
    app.commands.performance = backend.performance()
    expected = preview(backend, Request("instances.start", profile.id))
    effects = list(run.effects)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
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
            assert app.focused is app.screen.query_one("#review-back")
            await pilot.press("s")
            await settle(pilot)
            assert IMAGE in str(app.screen.query_one("#review-details", Static).content)
            assert not app.screen.query_one("#review-start").display
            await pilot.press("s")
            await settle(pilot)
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
            await wait_until(pilot, lambda: "View instance" in rendered(app), "launch observed")
            progress = app.screen
            jobs = backend.jobs.recent()
            assert app.focused is progress.query_one("#review-job")

            async def inspect_launch(origin: str, *, pointer: bool) -> None:
                source = app.screen
                assert "Inference verification Unknown" in " ".join(rendered(app).split())
                assert source.query_one(f"#{origin}-instance").has_class("-recommended")
                if pointer:
                    assert await pilot.click(f"#{origin}-instance")
                else:
                    await pilot.press("v")
                await settle(pilot)
                assert isinstance(app.screen, InstanceDetails)
                assert app.screen.current
                assert app.screen.current[1].key == instance.key
                assert "Inference verification: Unknown" in rendered(app)
                assert "Verify inference" in rendered(app)
                assert "127.0.0.1:5190" in rendered(app)
                if pointer:
                    assert await pilot.click("#instance-logs")
                else:
                    await pilot.press("l")
                await settle(pilot)
                assert app.screen.id == "logs"
                await pilot.press("escape")
                await settle(pilot)
                assert app.screen.id == "instance"
                await pilot.press("escape")
                await settle(pilot)
                assert app.screen is source
                assert app.focused is not None
                assert app.focused.display
                assert not app.focused.disabled

            await inspect_launch("review", pointer=size[0] == 80)
            for width, height in ((79, 24), (80, 23), (60, 20)):
                await pilot.resize_terminal(width, height)
                await pilot.press("v", "j")
                await pilot.click(offset=(19, height - 1))
                await pilot.resize_terminal(*size)
                await settle(pilot)
                assert app.screen is progress
                check_bar(app)
            assert await pilot.click("#review-job")
            await settle(pilot)
            assert app.screen.id == "job"
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen is progress
            assert await pilot.click("#review-instance")
            await settle(pilot)
            assert isinstance(app.screen, InstanceDetails)
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen is progress
            await pilot.press("j")
            await settle(pilot)
            assert app.screen.id == "job"
            assert container in str(app.screen.query_one("VerticalScroll Static", Static).content)
            await inspect_launch("job", pointer=size[0] != 80)
            await pilot.press("escape", "escape")
            await settle(pilot)
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id
            await select_workspace(pilot, app, Workspace.JOBS)
            assert app.table.target
            assert app.table.target.key == queued.id
            await pilot.press("enter")
            await settle(pilot)
            await inspect_launch("job", pointer=size[0] == 80)
            await pilot.press("escape")
            await settle(pilot)
            assert app.table.target
            assert app.table.target.key == queued.id
            assert run.effects[len(effects) :] == ["create", "start"]
            assert not any(body for _, _, body in api.requests)
            assert backend.jobs.recent() == jobs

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


@pytest.mark.parametrize("changed", [False, True])
def test_prepare_reviews_only_completed_revision_when_opening_start(
    tmp_path: Path, changed: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            assert await pilot.click("#review-prepare")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "prepare"]
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Preparation complete" in rendered(app), "completion")
            origin = app.screen
            assert "Review start" in rendered(app)
            if changed:
                backend.profiles().edit(profile.id, 1, replace(profile.draft, port=5191))
            await pilot.press("g")
            await settle(pilot)
            if changed:
                assert "revision changed" in rendered(app)
                assert not app.screen.query_one("#review-start").display
            else:
                assert app.screen is not origin
                assert "127.0.0.1:5190" in rendered(app)
                assert app.focused is app.screen.query_one("#review-back")
                await pilot.press("escape")
                await settle(pilot)
                assert app.screen is origin
                assert "Preparation complete" in rendered(app)

    asyncio.run(exercise())
    assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES.items())
@pytest.mark.parametrize("mode", MODES)
def test_start_frames_show_observed_readiness_after_delayed_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    available = False

    def listing(port: int, path: str, body: bytes) -> bytes:
        if not available:
            raise Problem(Reason.UNAVAILABLE, "API unavailable")
        return ready(port, path, body)

    backend, profile = prepared(tmp_path, External())
    backend = replace(backend, verifier=Verifier(listing))
    app = mounted_editor(backend, monkeypatch, mode)
    assert app.commands is not None
    app.commands.performance = backend.performance()

    async def exercise() -> None:
        nonlocal available
        async with app.run_test(size=size) as pilot:
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            capture_frame(app, tmp_path, mode, "L00", profile.draft.name, "Review start")
            await pilot.press("g")
            await settle(pilot)
            decision = capture_frame(app, tmp_path, mode, "L01", "Back", "local-api", "5190")
            assert "0000:04:00.0" in decision
            assert "Estimated VRAM" in decision
            await pilot.press("s")
            await settle(pilot)
            capture_frame(app, tmp_path, mode, "L01D", "Hide details", "Image ID", "Arguments")
            await pilot.press("s")
            await settle(pilot)
            await pilot.press("tab")
            assert app.focused is app.screen.query_one("#review-start")
            await pilot.press("enter")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
            await pilot.press("tab")
            capture_frame(app, tmp_path, mode, "L02", "View job", "Queued")
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Starting" in rendered(app), "API pending")
            capture_frame(app, tmp_path, mode, "L03", "View job", "Starting", "local-api")
            assert "Ready" not in rendered(app)
            assert not app.screen.query_one("#review-instance").has_class("-recommended")
            assert "Recommended: View instance" not in rendered(app)
            available = True
            await wait_until(pilot, lambda: "Ready" in rendered(app), "API advertised")
            capture_frame(
                app,
                tmp_path,
                mode,
                "L04",
                "View job",
                "Ready",
                "Recommended: View instance",
                "Expected model advertised",
                "Start job Succeeded",
                "Container Running",
                "Inference verification Unknown",
            )
            roles = json.loads((tmp_path / "L04.json").read_text())["observed"]["roles"]
            assert any("View instance" in label for *_, label in roles["primary"])
            assert app.focused is app.screen.query_one("#review-job")
            await pilot.press("shift+tab")
            instance = app.screen.query_one("#review-instance")
            assert app.focused is instance
            await pilot.press("r")
            await settle(pilot)
            assert app.focused is instance
            await pilot.press("v")
            await settle(pilot)
            capture_frame(
                app,
                tmp_path,
                mode,
                "L05",
                "Logs",
                "Inference verification: Unknown",
                "Verify inference",
                "Container: Running",
                "Daemon: daemon-a",
            )

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["revision", "port", "gpu", "image"])
def test_start_refuses_admission_when_reviewed_target_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    effects = list(run.effects)
    app = mounted_editor(backend, monkeypatch, "dark")
    original_check = Hardware.check_port

    def busy(_host: Hardware, port: int) -> str:
        assert port == 5190
        raise Problem(Reason.CONFLICT, "TCP listener detected", remedy="Review port")

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            if change == "revision":
                backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Edited"))
            elif change == "port":
                monkeypatch.setattr(Hardware, "check_port", busy)
            elif change == "gpu":
                monkeypatch.setattr(Hardware, "gpus", lambda _: (replace(DEVICE, unique_id=43),))
            else:
                run.bundle = "f" * 64

            assert await pilot.click("#review-start")
            await settle(pilot)
            if "Check submission" in rendered(app):
                await pilot.press("k")
                await settle(pilot)
            assert not app.screen.query_one("#review-start").display
            if change == "port":
                capture_frame(app, tmp_path, "dark", "L10", "Back", "TCP listener", "recheck")
                monkeypatch.setattr(Hardware, "check_port", original_check)
                await pilot.press("r")
                await settle(pilot)
                assert "127.0.0.1:5190" in rendered(app)

    asyncio.run(exercise())
    assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())
    assert run.effects == effects


def test_start_rechecks_saved_installation_without_substituting_when_image_is_missing(
    tmp_path: Path,
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    effects = list(run.effects)
    missing = True

    def inspect(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if missing and argv[5:7] == ("image", "inspect") and argv[-1] == IMAGE:
            return Result(1, err="Error: No such image: missing")
        return run(argv, foreground=foreground)

    facts = dict(preview(backend, Request("instances.start", profile.id)).facts)
    installation = str(document(str(facts["references"]).encode())["installation"])
    backend.profiles().edit(profile.id, 1, replace(profile.draft, installation=installation))
    backend = replace(backend, docker=replace(backend.docker, run=inspect))
    app = ui(backend)

    async def exercise() -> None:
        nonlocal missing
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert "recheck" in rendered(app)
            assert "Saved installation" in " ".join(rendered(app).split())
            assert installation[:12] in rendered(app)
            assert not app.screen.query_one("#review-start").display
            app.save_screenshot("unavailable.svg", path=str(tmp_path))
            missing = False
            await pilot.press("r")
            await settle(pilot)
            assert app.screen.query_one("#review-start").display
            assert installation[:8] in rendered(app)

    asyncio.run(exercise())
    assert run.effects == effects
    assert backend.profiles().get(profile.id).draft.installation == installation


async def lose_start_reply(pilot: Pilot[None], backend: Launcher, run: External) -> tuple[Job, Job]:
    await settle(pilot)
    await pilot.press("g")
    await settle(pilot)
    assert await pilot.click("#review-start")
    await settle(pilot)
    (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
    run.lost = "start"
    pending = backend.run_worker(job.id, job.revision)
    assert pending.state == JobState.UNCERTAIN
    await pilot.press("r")
    await wait_until(pilot, lambda: "Needs a check" in rendered(pilot.app), "uncertain Start")
    return job, pending


def test_check_outcome_clears_inconclusive_notice_when_job_recovers_in_another_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await lose_start_reply(pilot, backend, run)
            with monkeypatch.context() as patch:
                patch.setattr(Process, "inspect", lambda _: Result(0, "not-json"))
                await pilot.press("e")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
                await settle(pilot)
                assert "Outcome still unknown" in rendered(app)

            await pilot.press("j")
            await settle(pilot)
            await pilot.press("e")
            await settle(pilot)
            assert await pilot.click("#reconcile-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled Job")
            await pilot.press("escape")
            await settle(pilot)

            assert "Ready" in check_bar(app)
            assert "Outcome still unknown" not in rendered(app)

    asyncio.run(exercise())


def test_check_outcome_discards_late_decision_when_operator_opens_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)
    entered, release = Event(), Event()
    inspect = Controls.inspect_job

    def delayed(self: Controls, job_id: str) -> Job:
        entered.set()
        assert release.wait(10)
        return inspect(self, job_id)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            job, pending = await lose_start_reply(pilot, backend, run)
            source = app.screen
            monkeypatch.setattr(Controls, "inspect_job", delayed)

            try:
                await pilot.press("e")
                await wait_until(pilot, entered.is_set, "decision inspection")
                await pilot.press("s")
            finally:
                release.set()
            await settle(pilot)

            assert app.screen is source
            assert "Hide details" in rendered(app)
            assert backend.operations().inspect_job(job.id) == pending

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("origin", ["review", "receipt", "jobs"])
def test_check_outcome_preserves_original_start_when_profile_changes(
    tmp_path: Path, size: tuple[int, int], origin: str
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    app = ui(backend)
    effects = list(run.effects)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            job, pending = await lose_start_reply(pilot, backend, run)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="New name"))
            await pilot.press("r")
            await wait_until(pilot, lambda: "Needs a check" in rendered(app), "uncertain Start")
            if origin == "receipt":
                await pilot.press("j")
            elif origin == "jobs":
                await pilot.press("escape")
                await settle(pilot)
                await select_workspace(pilot, app, Workspace.JOBS)
                assert app.table.target
                assert app.table.target.key == job.id
                await pilot.press("enter")
            await settle(pilot)
            source = app.screen
            screen = check_bar(app)
            assert "Check outcome…" in screen
            assert "New name" not in screen
            assert ("View job" in screen) == (origin == "review")
            assert "5190" in screen
            assert job.id in screen
            assert app.focused is source.query_one(f"#{source.id}-back")
            selector = "#review-outcome" if origin == "review" else "#job-reconcile"
            assert source.query_one(selector).has_class("-recommended")
            await pilot.press("e")
            await settle(pilot)
            decision = check_bar(app)
            assert "Check the Start outcome?" in decision
            assert "does not create or start another container" in " ".join(decision.split())
            assert job.id in decision
            assert job.review.store in decision
            assert f"Revision: {pending.revision}" in decision
            assert app.focused is app.screen.query_one("#reconcile-back")
            await pilot.press("enter")
            await settle(pilot)
            assert app.screen is source
            assert backend.operations().inspect_job(job.id) == pending

            assert await pilot.click(selector)
            await settle(pilot)
            if size[0] == 80:
                assert await pilot.click("#reconcile-confirm")
            else:
                await pilot.press("tab", "enter")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled launch")
            assert app.screen is source
            assert "Inference verification Unknown" in " ".join(check_bar(app).split())
            assert "Check outcome" not in rendered(app)
            assert source.query_one(f"#{source.id}-instance").has_class("-recommended")
            if origin == "review":
                assert app.focused is source.query_one("#review-job")
            await pilot.press("escape")
            await settle(pilot)
            if origin == "jobs":
                assert app.table.target
                assert app.table.target.key == job.id
            elif origin == "receipt":
                assert "Ready" in rendered(app)
            (finished,) = [
                j for j in backend.jobs.recent() if j.review.operation == "instances.start"
            ]
            assert finished.id == job.id
            assert finished.attempt == job.attempt
            assert finished.review == job.review
            assert finished.state == JobState.SUCCEEDED
            assert run.effects[len(effects) :] == ["create", "start"]

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES.items())
@pytest.mark.parametrize("mode", MODES)
def test_start_recommends_check_outcome_when_dispatch_reply_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            job, uncertain = await lose_start_reply(pilot, backend, run)
            capture_frame(
                app,
                tmp_path,
                mode,
                "L11",
                "Back",
                "Check outcome…",
                "View job",
                "Details",
                "daemon-a",
                "5190",
                job.id,
                "Do not repeat Start",
            )
            roles = json.loads((tmp_path / "L11.json").read_text())["observed"]["roles"]
            assert any("Check outcome" in label for *_, label in roles["primary"])
            if mode != "mono":
                caption = "The container may already exist"
                cell = caption_cell(app.export_screenshot(), caption, app.screen.region)
                ink = app.screen.get_style_at(*cell).color
                assert ink
                expected = tuple(bytes.fromhex(reference_palette(mode)["warn"][1:]))
                assert tuple(ink.get_truecolor()) == pytest.approx(expected, abs=1)
            await pilot.press("j")
            await settle(pilot)
            jobs = tmp_path / "jobs"
            jobs.mkdir()
            capture_frame(app, jobs, mode, "L11", "Back", "Check outcome…", "Steps", job.id)
            await pilot.press("escape")
            await settle(pilot)
            for key, width, height in (("", 79, 24), ("e", 80, 23)):
                if key:
                    await pilot.press(key)
                    await settle(pilot)
                    assert app.focused is app.screen.query_one("#reconcile-back")
                    capture_frame(
                        app,
                        tmp_path,
                        mode,
                        "X08",
                        "Back",
                        "Check outcome",
                        job.id,
                        job.review.store,
                    )
                screen = app.screen
                await pilot.resize_terminal(width, height)
                await pilot.press("e", "tab", "enter")
                await pilot.click(offset=(19, height - 1))
                await pilot.resize_terminal(*size)
                await settle(pilot)
                assert app.screen is screen
                assert backend.operations().inspect_job(job.id) == uncertain
            assert await pilot.click("#reconcile-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled launch")
            capture_frame(app, tmp_path, mode, "L04", "View job", "View instance", "Ready")

    asyncio.run(exercise())


@pytest.mark.parametrize("lost_start", [False, True])
def test_start_preserves_submission_when_admission_reply_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_start: bool
) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    effects = list(run.effects)
    app = ui(backend)
    admit = Controls.approve
    receipts: list[Receipt] = []

    def lose_response(self: Controls, review: Review, submission_id: str) -> Receipt | Review:
        receipt = admit(self, review, submission_id)
        assert isinstance(receipt, Receipt)
        receipts.append(receipt)
        raise Problem(Reason.UNCERTAIN, "Response lost")

    monkeypatch.setattr(Controls, "approve", lose_response)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            await pilot.click("#review-start", times=2)
            await settle(pilot)
            (receipt,) = receipts
            assert receipt.submission_id in rendered(app)
            await pilot.resize_terminal(79, 23)
            await pilot.press("enter", "g")
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            assert "Check submission" in rendered(app)
            assert "Check outcome" not in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            if lost_start:
                run.lost = "start"
            admitted = backend.run_worker(receipt.job_id, 1)
            assert admitted.state == (JobState.UNCERTAIN if lost_start else JobState.SUCCEEDED)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="New name"))
            await pilot.press("r")
            await wait_for_profile(pilot, app, profile.id, 2)
            await pilot.press("g")
            await settle(pilot)
            assert receipt.submission_id in rendered(app)
            await pilot.press("k")
            await settle(pilot)
            if lost_start:
                assert "Check outcome…" in check_bar(app)
                assert "Check submission" not in rendered(app)
                assert receipt.job_id in rendered(app)
                assert backend.operations().inspect_job(receipt.job_id) == admitted
                await pilot.press("e")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "original launch")
            await pilot.press("s")
            await settle(pilot)
            assert "Local" in rendered(app)
            assert "New name" not in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            await pilot.press("j")
            await settle(pilot)
            await pilot.press("s")
            await settle(pilot)
            assert receipt.job_id in rendered(app)

    asyncio.run(exercise())
    assert len(receipts) == 1
    assert run.effects[len(effects) :] == ["create", "start"]


def test_start_keeps_approval_when_projected_vram_exceeds_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpu = replace(DEVICE, vram_bytes=1 << 30)
    monkeypatch.setattr(Hardware, "gpus", lambda _: (gpu,))
    backend, _ = prepared(tmp_path, External())
    app = mounted_editor(backend, monkeypatch, "dark")

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            capture_frame(app, tmp_path, "dark", "L01", "Back", "exceeds VRAM", "Start instance")
            assert not app.screen.query_one("#review-start").disabled

    asyncio.run(exercise())


@pytest.mark.parametrize("state", ["Model mismatch", "Startup timeout", "Needs a check"])
def test_start_withholds_ready_when_expected_service_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)

    def listing(_port: int, path: str, _body: bytes) -> bytes:
        assert path == "/v1/models"
        if state == "Model mismatch":
            return b'{"data":[{"id":"local-api-other"}]}'
        raise Problem(Reason.UNAVAILABLE, "API unavailable")

    backend = replace(backend, verifier=Verifier(listing))
    app = mounted_editor(backend, monkeypatch, "dark")
    if state == "Needs a check":
        run.lost = "create"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert await pilot.click("#review-start")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
            result = backend.run_worker(job.id, job.revision)
            expected = JobState.UNCERTAIN if state == "Needs a check" else JobState.SUCCEEDED
            assert result.state == expected
            if state == "Startup timeout":
                clock = SimpleNamespace(time=lambda: time.time() + 601)
                monkeypatch.setattr("llm_recipes.application.instances.time", clock)
            effects = list(run.effects)
            await pilot.press("r")
            await wait_until(pilot, lambda: state in rendered(app), state)
            assert "Ready" not in rendered(app)
            if state == "Needs a check":
                capture_frame(app, tmp_path, "dark", "L11", "Back", state, "View job")
                assert "View instance" not in rendered(app)
            else:
                assert not app.screen.query_one("#review-instance").has_class("-recommended")
                assert "Check outcome" not in rendered(app)
                assert "Inference verification Unknown" in " ".join(rendered(app).split())
                app.save_screenshot(f"{state}.svg", path=str(tmp_path))
            await pilot.press("j")
            await settle(pilot)
            assert state in rendered(app)
            assert "Ready" not in rendered(app)
            assert run.effects == effects
            if state == "Needs a check":
                assert await pilot.click("#job-reconcile")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
                await settle(pilot)
                failure = check_bar(app)
                assert "Failed" in failure
                assert "Check outcome" not in failure
                assert "Review failed" in failure
                assert backend.operations().inspect_job(job.id).state == JobState.FAILED
                assert run.effects == effects
                app.save_screenshot("failed.svg", path=str(tmp_path))

    asyncio.run(exercise())


def test_view_instance_refuses_replacement_between_completion_and_dispatch(tmp_path: Path) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert await pilot.click("#review-start")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
            result = backend.run_worker(job.id, job.revision)
            await wait_until(pilot, lambda: "Ready" in rendered(app), "launch completion")
            container = str(dict(result.progress[0].outputs)["container"])
            effects = list(run.effects)
            run.processes[container].id = "f" * 64

            await pilot.press("v")
            await settle(pilot)
            assert "Unavailable" in rendered(app)
            assert "Ready" not in rendered(app)
            assert not app.screen.query_one("#instance-logs").display
            await pilot.press("escape")
            await settle(pilot)
            assert "View instance" not in rendered(app)
            assert "View job" in rendered(app)
            assert "Ready" not in rendered(app)
            assert run.effects == effects

    asyncio.run(exercise())


def test_start_blocks_when_host_memory_evidence_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = prepared(tmp_path, External())
    app = ui(backend)

    def unavailable(_host: Hardware) -> int:
        raise Problem(Reason.UNAVAILABLE, "Host capacity unknown")

    monkeypatch.setattr(Hardware, "memory", unavailable)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert "Host capacity unknown" in rendered(app)
            assert not app.screen.query_one("#review-start").display

    asyncio.run(exercise())


@pytest.mark.parametrize("origin", ["review", "job"])
def test_cancel_observes_successful_launch_when_worker_finishes_inside_more(
    tmp_path: Path, origin: str
) -> None:
    backend, _ = prepared(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert await pilot.click("#review-start")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
            if origin == "job":
                await pilot.press("j")
                await settle(pilot)
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index(f"{origin}.cancel")
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED

            assert await pilot.click(menu, offset=(2, index))
            await wait_until(pilot, lambda: "View instance" in rendered(app), "launch won race")
            assert "Job changed before confirmation" in rendered(app)
            assert "Ready" in rendered(app)

    asyncio.run(exercise())


def failed_start(tmp_path: Path) -> Launcher:
    run = External()
    backend, profile = prepared(tmp_path, run)
    run.lost = "create"
    key = approve(backend, preview(backend, Request("instances.start", profile.id)), "lost")
    pending = backend.run_worker(key, 1)
    assert backend.operations().reconcile(key, pending.revision).state == JobState.FAILED
    run.lost = ""
    return backend


@pytest.mark.parametrize("size", PRINCIPAL)
def test_retry_start_preserves_capacity_warning_when_creation_failure_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    gpu = replace(DEVICE, vram_bytes=1 << 30)
    monkeypatch.setattr(Hardware, "gpus", lambda _: (gpu,))
    backend = failed_start(tmp_path)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await settle(pilot)
            await activate_action(pilot, app, "job.retry_failed")
            await settle(pilot)
            decision = check_bar(app)
            assert "Projected GPU use exceeds VRAM" in decision
            assert "Estimated VRAM" in decision
            assert app.focused is app.screen.query_one("#review-back")
            assert await pilot.click("#review-retry")
            await settle(pilot)
            assert "Waiting to start Local" in rendered(app)
            (retry,) = [j for j in backend.jobs.recent() if j.state == JobState.QUEUED]
            assert backend.run_worker(retry.id, retry.revision).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "View instance" in rendered(app), "retry launch")
            assert "Ready" in rendered(app)

    asyncio.run(exercise())


def test_retry_start_withholds_stale_estimate_when_admission_replaces_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = failed_start(tmp_path)
    jobs = backend.jobs.recent()
    app = ui(backend)

    def unavailable(_host: Hardware) -> int:
        raise Problem(Reason.UNAVAILABLE, "Host capacity unknown")

    def changed(_self: Controls, review: Review, submission_id: str) -> Review:
        return replace(review, warnings=("Capacity changed",))

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await settle(pilot)
            await activate_action(pilot, app, "job.retry_failed")
            await settle(pilot)
            assert "Estimated VRAM" in rendered(app)

            monkeypatch.setattr(Controls, "approve", changed)
            monkeypatch.setattr(Hardware, "memory", unavailable)
            assert await pilot.click("#review-retry")
            await settle(pilot)

            assert "Host capacity unknown" in rendered(app)
            assert "Estimated VRAM" not in rendered(app)
            assert not app.screen.query_one("#review-retry").display
            assert backend.jobs.recent() == jobs

    asyncio.run(exercise())


def test_start_offers_foreground_inspection_when_docker_access_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    expired = False

    def inspect(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if expired and argv[5] == "info":
            raise Problem(Reason.INTERACTIVE, "Docker authentication required")
        return run(argv, foreground=foreground)

    app = ui(replace(backend, docker=replace(backend.docker, run=inspect)))
    app.reads.authenticate = lambda: pytest.fail("Access must not be requested automatically")

    async def exercise() -> None:
        nonlocal expired
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            assert await pilot.click("#review-start")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            expired = True
            await pilot.press("r")
            await settle(pilot)
            assert "Authenticate and inspect" in rendered(app)
            assert "View instance" not in rendered(app)
            await pilot.press("j")
            await settle(pilot)
            assert "Authenticate and inspect" in rendered(app)
            assert "View instance" not in rendered(app)
            monkeypatch.setattr(app.reads, "challenge", lambda: "Authentication cancelled")
            await pilot.press("a")
            await settle(pilot)
            assert "Authentication cancelled" in rendered(app)
            assert "View instance" not in rendered(app)

    asyncio.run(exercise())
