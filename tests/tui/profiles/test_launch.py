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

from llm_recipes.application.contracts import Job, JobState, Receipt, Request, Snapshot, Workspace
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


async def wait_for_start(pilot: Pilot[None]) -> None:
    await settle(pilot)
    await wait_until(pilot, lambda: "Enter Start" in rendered(pilot.app), "inline Start preview")


async def submit_start(pilot: Pilot[None], backend: Launcher) -> Job:
    await wait_for_start(pilot)
    await pilot.press("enter")
    await settle(pilot)
    await wait_until(pilot, lambda: rendered(pilot.app).count("Queued") >= 2, "queued Start")
    (job,) = [j for j in backend.jobs.recent() if j.review.operation == "instances.start"]
    assert job.state == JobState.QUEUED
    return job


def test_refresh_withholds_stale_profile_commands_while_inventory_is_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = prepared(tmp_path, External())
    jobs = backend.jobs.recent()
    app = ui(backend)
    observe = Launcher.observe
    resume = Event()

    def delayed(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.PROFILES:
            assert resume.wait(5)
        return observe(launcher, scope, subject)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_start(pilot)
            monkeypatch.setattr(Launcher, "observe", delayed)
            try:
                await pilot.press("r")
                await wait_until(pilot, lambda: "Refreshing" in rendered(app), "pending refresh")
                footer = rendered(app).splitlines()[-1]
                assert "View profile" not in footer
                assert "Prepare" not in footer
                assert "Start" not in footer
                await pilot.press("enter", "p", "g")
                assert len(app.screen_stack) == 1
            finally:
                resume.set()
            await wait_for_start(pilot)

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs


@pytest.mark.parametrize("size", PRINCIPAL)
def test_start_links_exact_instance_from_preview_through_job_details(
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
            await wait_for_start(pilot)
            shell = app.screen
            assert app.focused is app.table
            assert "127.0.0.1:5190" in check_bar(app)
            await pilot.press("i")
            await settle(pilot)
            body = str(app.screen.query_one("#profile-facts", Static).content)
            assert expected.digest in body
            assert IMAGE in body
            await pilot.press("v")
            await settle(pilot)
            body = str(app.screen.query_one("#profile-facts", Static).content)
            assert "Preview only" in body
            assert str(dict(expected.facts)["argv"]) in body
            assert run.effects == effects
            await pilot.press("escape")
            await wait_for_start(pilot)
            assert app.screen is shell
            assert app.focused is app.table

            assert await pilot.click("#shell-start")
            await settle(pilot)
            assert app.screen is shell
            (queued,) = [
                j for j in backend.jobs.recent() if j.review.operation == "instances.start"
            ]
            assert queued.review == expected
            assert queued.state == JobState.QUEUED
            assert backend.run_worker(queued.id, queued.revision).state == JobState.SUCCEEDED
            (instance,) = backend.observe(Workspace.INSTANCES).rows
            container = str(dict(instance.details)["container"])
            await wait_until(pilot, lambda: "Connect" in rendered(app), "launch observed")
            jobs = backend.jobs.recent()

            async def inspect_launch(*, pointer: bool) -> None:
                source = app.screen
                assert source.id == "job"
                assert "Inference verification Unknown" in " ".join(rendered(app).split())
                assert source.query_one("#job-instance").has_class("-recommended")
                assert container in str(source.query_one("VerticalScroll Static", Static).content)
                if pointer:
                    assert await pilot.click("#job-instance")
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

            for width, height in ((79, 24), (80, 23), (60, 20)):
                await pilot.resize_terminal(width, height)
                await pilot.press("enter", "j")
                await pilot.click(offset=(19, height - 1))
                await pilot.resize_terminal(*size)
                await settle(pilot)
                await wait_until(
                    pilot, lambda: "Enter Connect" in rendered(app), "resized decision"
                )
                assert app.screen is shell
                check_bar(app)
            assert await pilot.click("#shell-preparation")
            await settle(pilot)
            await inspect_launch(pointer=size[0] != 80)
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen is shell
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id
            await select_workspace(pilot, app, Workspace.JOBS)
            assert app.table.target
            assert app.table.target.key == queued.id
            await pilot.press("enter")
            await settle(pilot)
            await inspect_launch(pointer=size[0] == 80)
            await pilot.press("escape")
            await settle(pilot)
            assert app.table.target
            assert app.table.target.key == queued.id
            assert run.effects[len(effects) :] == ["create", "start"]
            assert not any(body for _, _, body in api.requests)
            assert backend.jobs.recent() == jobs

    asyncio.run(exercise())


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


def test_prepare_prevents_stale_start_when_completed_revision_changes(tmp_path: Path) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "missing work")
            shell = app.screen
            await pilot.press("p")
            await settle(pilot)
            (job,) = [j for j in backend.jobs.recent() if j.review.operation == "prepare"]
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            await wait_for_start(pilot)
            assert "127.0.0.1:5190" in rendered(app)
            assert app.screen is shell
            assert app.focused is app.table
            effects = list(run.effects)

            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Updated"))
            await pilot.press("g")
            await wait_for_profile(pilot, app, profile.id, 2)
            await wait_for_start(pilot)

            assert app.screen is shell
            assert "Enter Start Updated" in rendered(app)
            assert run.effects == effects
            assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())

    asyncio.run(exercise())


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

    backend, _ = prepared(tmp_path, External())
    backend = replace(backend, verifier=Verifier(listing))
    app = mounted_editor(backend, monkeypatch, mode)
    assert app.commands is not None
    app.commands.performance = backend.performance()

    async def exercise() -> None:
        nonlocal available
        async with app.run_test(size=size) as pilot:
            job = await submit_start(pilot, backend)
            capture_frame(app, tmp_path, mode, "L02", "Local", "Queued")
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            app.poll()
            await wait_until(pilot, lambda: "Starting" in rendered(app), "API pending")
            capture_frame(app, tmp_path, mode, "L03", "Local", "Starting", "local-api")
            assert "Ready" not in rendered(app)
            assert "Connect" not in rendered(app)
            assert app.focused is app.table

            available = True
            app.poll()
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "API advertised")
            assert "Ready" in check_bar(app)
            assert app.focused is app.table
            await pilot.press("j")
            await settle(pilot)
            capture_frame(
                app,
                tmp_path,
                mode,
                "L04",
                "Back",
                "Ready",
                "Recommended: View instance",
                "Expected model advertised",
                "Start job Succeeded",
                "Container Running",
                "Inference verification Unknown",
            )
            roles = json.loads((tmp_path / "L04.json").read_text())["observed"]["roles"]
            assert any("View instance" in label for *_, label in roles["primary"])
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


@pytest.mark.parametrize("change", ["port", "gpu", "image"])
def test_start_refuses_admission_when_previewed_target_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    effects = list(run.effects)
    app = mounted_editor(backend, monkeypatch, "dark")
    original_check = Hardware.check_port

    def busy(_host: Hardware, port: int) -> str:
        assert port == 5190
        raise Problem(Reason.CONFLICT, "TCP listener detected", remedy="Review port")

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_start(pilot)
            shell = app.screen
            if change == "port":
                monkeypatch.setattr(Hardware, "check_port", busy)
            elif change == "gpu":
                monkeypatch.setattr(Hardware, "gpus", lambda _: (replace(DEVICE, unique_id=43),))
            else:
                run.bundle = "f" * 64

            await pilot.press("enter")
            await settle(pilot)

            assert app.screen is shell
            assert "Enter Start" not in rendered(app)
            if "Check submission" in rendered(app):
                await pilot.press("enter")
                await settle(pilot)
            assert app.profile_flow is not None
            assert app.profile_flow.decision.problem
            if change == "port":
                capture_frame(app, tmp_path, "dark", "L10", "Local", "TCP listener")
                monkeypatch.setattr(Hardware, "check_port", original_check)
                await pilot.press("r")
                await wait_for_start(pilot)
                assert "127.0.0.1:5190" in rendered(app)

    asyncio.run(exercise())
    assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())
    assert run.effects == effects


def test_start_requires_new_decision_when_engine_changes_after_preview(tmp_path: Path) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    effects = list(run.effects)
    upgraded = False

    def inspect(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if upgraded and argv[5] == "info":
            return Result(0, "daemon-a 28.1.1")
        return run(argv, foreground=foreground)

    backend = replace(backend, docker=replace(backend.docker, run=inspect))
    app = ui(backend)

    async def exercise() -> None:
        nonlocal upgraded
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_start(pilot)
            shell = app.screen
            upgraded = True
            updated = preview(backend, Request("instances.start", profile.id))

            await pilot.press("g")
            await wait_until(pilot, lambda: "Enter Review changes" in rendered(app), "new decision")
            assert app.screen is shell
            assert "Enter Start" not in rendered(app)
            await pilot.press("enter")
            await settle(pilot)
            body = str(app.screen.query_one("#profile-facts", Static).content)
            assert "28.1.1" in body
            assert updated.digest in body
            await pilot.press("escape")
            await wait_for_start(pilot)
            assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())
            assert run.effects == effects
            job = await submit_start(pilot, backend)
            assert job.review == updated
            assert run.effects == effects

    asyncio.run(exercise())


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
            await wait_until(pilot, lambda: "Blocked" in rendered(app), "missing installation")
            assert "Local Docker resource missing" in rendered(app)
            assert "Enter Start" not in rendered(app)
            app.save_screenshot("unavailable.svg", path=str(tmp_path))
            missing = False
            await pilot.press("r")
            await wait_for_start(pilot)
            await pilot.press("i")
            await settle(pilot)
            assert installation in str(app.screen.query_one("#profile-facts", Static).content)

    asyncio.run(exercise())
    assert run.effects == effects
    assert backend.profiles().get(profile.id).draft.installation == installation


async def lose_start_reply(pilot: Pilot[None], backend: Launcher, run: External) -> tuple[Job, Job]:
    job = await submit_start(pilot, backend)
    run.lost = "start"
    pending = backend.run_worker(job.id, job.revision)
    assert pending.state == JobState.UNCERTAIN
    await pilot.press("r")
    await wait_until(pilot, lambda: "Enter Check outcome" in rendered(pilot.app), "uncertain Start")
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
                await pilot.press("enter")
                await settle(pilot)
                assert "Outcome still unknown" in rendered(app)

            await pilot.press("j")
            await settle(pilot)
            await pilot.press("e")
            await settle(pilot)
            assert await pilot.click("#reconcile-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled Job")
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "reconciled profile")

            assert "Ready" in check_bar(app)
            assert "Outcome still unknown" not in rendered(app)

    asyncio.run(exercise())


def test_check_outcome_keeps_help_focused_when_reconciliation_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)
    entered, release = Event(), Event()
    reconcile = Controls.reconcile
    checks: list[tuple[str, int]] = []

    def delayed(self: Controls, job_id: str, revision: int) -> Job:
        checks.append((job_id, revision))
        entered.set()
        assert release.wait(10)
        return reconcile(self, job_id, revision)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            job, pending = await lose_start_reply(pilot, backend, run)
            monkeypatch.setattr(Controls, "reconcile", delayed)
            try:
                await pilot.press("enter")
                await wait_until(pilot, entered.is_set, "outcome check")
                await pilot.press("ctrl+p")
                await wait_until(pilot, lambda: app.screen.id == "help", "help")
                help_screen = app.screen
                focus = app.focused
            finally:
                release.set()
            await settle(pilot)

            assert app.screen is help_screen
            assert app.focused is focus
            assert checks == [(job.id, pending.revision)]
            assert backend.operations().inspect_job(job.id).state == JobState.SUCCEEDED
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "reconciled profile")
            assert app.focused is app.table

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("origin", ["profiles", "receipt", "jobs"])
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
            await wait_for_profile(pilot, app, profile.id, 2)
            await wait_until(
                pilot, lambda: "Enter Check outcome" in rendered(app), "original Start"
            )
            shell = app.screen
            if origin == "profiles":
                assert job.id in check_bar(app)
                assert app.focused is app.table
                if size[0] == 80:
                    assert await pilot.click("#shell-profile_outcome")
                else:
                    await pilot.press("enter")
                await wait_for_start(pilot)
                assert app.screen is shell
                assert "Connect" not in rendered(app)
            else:
                if origin == "receipt":
                    await pilot.press("j")
                else:
                    await select_workspace(pilot, app, Workspace.JOBS)
                    assert app.table.target
                    assert app.table.target.key == job.id
                    await pilot.press("enter")
                await settle(pilot)
                source = app.screen
                screen = check_bar(app)
                assert "Check outcome…" in screen
                assert "New name" not in screen
                assert "5190" in screen
                assert job.id in screen
                assert app.focused is source.query_one("#job-back")
                assert source.query_one("#job-reconcile").has_class("-recommended")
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

                assert await pilot.click("#job-reconcile")
                await settle(pilot)
                if size[0] == 80:
                    assert await pilot.click("#reconcile-confirm")
                else:
                    await pilot.press("tab", "enter")
                await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled launch")
                assert app.screen is source
                assert "Inference verification Unknown" in " ".join(check_bar(app).split())
                assert source.query_one("#job-instance").has_class("-recommended")
                await pilot.press("escape")
                await settle(pilot)
                if origin == "jobs":
                    assert app.table.target
                    assert app.table.target.key == job.id
                else:
                    await wait_for_start(pilot)
                    assert "Connect" not in rendered(app)
            assert "Check outcome" not in rendered(app)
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
            capture_frame(app, tmp_path, mode, "L11", "Local", "Check outcome", job.id)
            roles = json.loads((tmp_path / "L11.json").read_text())["observed"]["roles"]
            assert any("Check outcome" in label for *_, label in roles["primary"])
            for width, height in ((79, 24), (80, 23)):
                screen = app.screen
                await pilot.resize_terminal(width, height)
                await pilot.press("enter", "j")
                await pilot.click(offset=(19, height - 1))
                await pilot.resize_terminal(*size)
                await settle(pilot)
                assert app.screen is screen
                assert backend.operations().inspect_job(job.id) == uncertain
            await pilot.press("j")
            await settle(pilot)
            jobs = tmp_path / "jobs"
            jobs.mkdir()
            capture_frame(
                app,
                jobs,
                mode,
                "L11",
                "Back",
                "Check outcome…",
                "Steps",
                job.id,
                "Do not repeat Start",
                "daemon-a",
                "5190",
            )
            if mode != "mono":
                caption = "The container may already exist"
                cell = caption_cell(app.export_screenshot(), caption, app.screen.region)
                ink = app.screen.get_style_at(*cell).color
                assert ink
                expected = tuple(bytes.fromhex(reference_palette(mode)["warn"][1:]))
                assert tuple(ink.get_truecolor()) == pytest.approx(expected, abs=1)
            await pilot.press("e")
            await settle(pilot)
            assert app.focused is app.screen.query_one("#reconcile-back")
            capture_frame(
                app, tmp_path, mode, "X08", "Back", "Check outcome", job.id, job.review.store
            )
            guard = app.screen
            await pilot.resize_terminal(80, 23)
            await pilot.press("tab", "enter")
            await pilot.click(offset=(19, 22))
            await pilot.resize_terminal(*size)
            await settle(pilot)
            assert app.screen is guard
            assert backend.operations().inspect_job(job.id) == uncertain
            assert await pilot.click("#reconcile-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "reconciled launch")
            capture_frame(app, tmp_path, mode, "L04", "Back", "View instance", "Ready")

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
    inspect = Controls.inspect_submission
    checks: list[str] = []

    def check(self: Controls, submission_id: str) -> Receipt | None:
        checks.append(submission_id)
        return inspect(self, submission_id)

    def lose_response(self: Controls, review: Review, submission_id: str) -> Receipt | Review:
        receipt = admit(self, review, submission_id)
        assert isinstance(receipt, Receipt)
        receipts.append(receipt)
        raise Problem(Reason.UNCERTAIN, "Response lost")

    monkeypatch.setattr(Controls, "approve", lose_response)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_start(pilot)
            shell = app.screen
            await pilot.click("#shell-start", times=2)
            await settle(pilot)
            (receipt,) = receipts
            assert "Check submission" in rendered(app)
            monkeypatch.setattr(Controls, "inspect_submission", check)
            await pilot.resize_terminal(79, 23)
            await pilot.press("enter", "g")
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            assert "Check submission" in rendered(app)
            assert "Check outcome" not in rendered(app)
            if lost_start:
                run.lost = "start"
            admitted = backend.run_worker(receipt.job_id, 1)
            assert admitted.state == (JobState.UNCERTAIN if lost_start else JobState.SUCCEEDED)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="New name"))
            await pilot.press("r")
            await wait_for_profile(pilot, app, profile.id, 2)
            assert "Check submission" in rendered(app)
            if lost_start:
                assert await pilot.click("#shell-profile_check")
                await settle(pilot)
                assert "Check outcome" in check_bar(app)
                assert "Check submission" not in rendered(app)
                assert receipt.job_id in rendered(app)
                assert backend.operations().inspect_job(receipt.job_id) == admitted
                assert await pilot.click("#shell-profile_outcome")
            else:
                await pilot.press("enter")
            await wait_for_start(pilot)
            assert checks == [receipt.submission_id]
            assert app.screen is shell
            assert "Connect" not in rendered(app)
            await select_workspace(pilot, app, Workspace.JOBS)
            assert app.table.target
            assert app.table.target.key == receipt.job_id
            await pilot.press("enter")
            await settle(pilot)
            assert "Local" in rendered(app)
            assert "New name" not in rendered(app)
            assert "Ready" in rendered(app)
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
            await wait_for_start(pilot)
            capture_frame(app, tmp_path, "dark", "L01", "Local", "exceeds VRAM", "Enter Start")
            assert not app.screen.query_one("#shell-start").disabled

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
            job = await submit_start(pilot, backend)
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
            assert "Connect" not in rendered(app)
            if state == "Needs a check":
                capture_frame(app, tmp_path, "dark", "L11", "Local", state, "Check outcome")
            else:
                assert "Check outcome" not in rendered(app)
                app.save_screenshot(f"{state}.svg", path=str(tmp_path))
            await pilot.press("j")
            await wait_until(
                pilot, lambda: app.screen.id == "job" and state in rendered(app), "Start job"
            )
            assert state in rendered(app)
            assert "Ready" not in rendered(app)
            assert run.effects == effects
            if state == "Needs a check":
                assert await pilot.click("#job-reconcile")
                await settle(pilot)
                assert await pilot.click("#reconcile-confirm")
                await wait_until(pilot, lambda: "Review failed" in rendered(app), "failed Start")
                failure = check_bar(app)
                assert "Failed" in failure
                assert "Check outcome" not in failure
                assert "Review failed" in failure
                assert backend.operations().inspect_job(job.id).state == JobState.FAILED
                assert run.effects == effects
                app.save_screenshot("failed.svg", path=str(tmp_path))
            else:
                assert "Inference verification Unknown" in " ".join(rendered(app).split())
                assert not app.screen.query_one("#job-instance").has_class("-recommended")

    asyncio.run(exercise())


def test_connect_refuses_replacement_between_completion_and_dispatch(tmp_path: Path) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            job = await submit_start(pilot, backend)
            result = backend.run_worker(job.id, job.revision)
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "launch completion")
            container = str(dict(result.progress[0].outputs)["container"])
            effects = list(run.effects)
            run.processes[container].id = "f" * 64

            await pilot.press("enter")
            await settle(pilot)
            assert len(app.screen_stack) == 1
            assert "Container does not match the reviewed launch" in rendered(app)
            assert "Enter Connect" not in rendered(app)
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
            assert "Enter Start" not in rendered(app)
            assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())

    asyncio.run(exercise())


def test_cancel_requires_confirmation_for_queued_start(tmp_path: Path) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)
    effects = list(run.effects)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            job = await submit_start(pilot, backend)
            shell = app.screen
            await activate_action(pilot, app, "shell.profile_cancel")
            await settle(pilot)
            assert app.focused is app.screen.query_one("#cancel-back")
            await pilot.press("enter")
            await settle(pilot)
            assert app.screen is shell
            assert backend.operations().inspect_job(job.id) == job

            await activate_action(pilot, app, "shell.profile_cancel")
            await settle(pilot)
            assert await pilot.click("#cancel-confirm")
            await settle(pilot)

            assert app.screen is shell
            assert backend.operations().inspect_job(job.id).state == JobState.CANCELLED
            assert run.effects == effects

    asyncio.run(exercise())


@pytest.mark.parametrize("origin", ["shell", "job"])
def test_cancel_observes_successful_launch_when_worker_finishes_inside_more(
    tmp_path: Path, origin: str
) -> None:
    run = External()
    backend, _ = prepared(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            job = await submit_start(pilot, backend)
            if origin == "job":
                await pilot.press("j")
                await settle(pilot)
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index(
                "shell.profile_cancel" if origin == "shell" else "job.cancel"
            )
            finished = backend.run_worker(job.id, job.revision)
            assert finished.state == JobState.SUCCEEDED
            effects = list(run.effects)

            assert await pilot.click(menu, offset=(2, index))
            if origin == "shell":
                await settle(pilot)
                assert await pilot.click("#cancel-confirm")
            await wait_until(pilot, lambda: "Ready" in rendered(app), "launch won race")
            if origin == "job":
                assert "Job changed before confirmation" in rendered(app)
            assert backend.operations().inspect_job(job.id) == finished
            assert run.effects == effects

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
            job = await submit_start(pilot, backend)
            assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
            expired = True
            await pilot.press("r")
            await settle(pilot)
            assert "Check Docker access" in rendered(app)
            assert "Connect" not in rendered(app)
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
