import asyncio
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from threading import Barrier

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.detached import Detached
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import ACTIONS, edges
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.storage import StorageApp
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from tests.instances.external import External, Hardware
from tests.models.fixtures import gguf
from tests.models.import_fixture import queue_import
from tests.preparation.fixtures import Engine
from tests.preparation.test_execution import admit, start
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("conflict", ["other-database", "during-startup"])
def test_tui_blocks_writes_and_management_on_authority_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    authority = tmp_path / "fixed"
    backend = launcher(None, True, authority=authority)
    store = backend.store.initialize()
    review = Review(store, "build", "one", (Step("build", "one"),))
    admitted = backend.jobs.admit(review, "submit")
    original = backend.store.roots.data
    other = tmp_path / "other"
    if conflict == "other-database":
        monkeypatch.setenv("XDG_STATE_HOME", str(other))
    else:
        cleanup = Launcher.cleanup

        def change_root(app: Launcher) -> object:
            original.rename(other)
            return cleanup(app)

        monkeypatch.setattr(Launcher, "cleanup", change_root)

    async def inspect(ui: LauncherApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            for scope, key in ((Workspace.PROFILES, "n"), (Workspace.JOBS, "ctrl+g")):
                await select_workspace(pilot, ui, scope)
                assert ui.table.scope == scope
                assert ui.table.reason
                assert ui.table.selected is None
                await pilot.press(key)
                assert len(ui.screen_stack) == 1
            assert "Remove selected" not in rendered(ui)

    async def inspect_storage(ui: StorageApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+i")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert "Registered database:" in rendered(ui)
            await pilot.press("ctrl+d", "ctrl+w", "ctrl+u", "ctrl+n")
            assert "Continue to Profiles" not in rendered(ui)
            assert ui.recovered is None
            await pilot.press("escape")

    monkeypatch.setattr(StorageApp, "run", lambda self: asyncio.run(inspect_storage(self)))
    monkeypatch.setattr(LauncherApp, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["--offline", "tui"], authority=authority) == 0
    if conflict == "during-startup":
        other.rename(original)
    assert backend.jobs.inspect_job(admitted.job_id).state == JobState.QUEUED
    assert not other.exists()


def test_tui_opens_offline_workspace_with_admitted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    backend = launcher(None, True, authority=authority)
    review = Review(backend.store.initialize(), "build", "one", (Step("build", "one"),))
    receipt = backend.jobs.admit(review, "submit")
    seen: list[str] = []

    async def inspect(ui: LauncherApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            assert ui.tabs.active == Workspace.PROFILES
            await select_workspace(pilot, ui, Workspace.JOBS)
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert "queued" in rendered(ui)
            assert ui.table.selected
            seen.append(ui.table.selected.key)

    monkeypatch.setattr(LauncherApp, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["--offline", "tui"], authority=authority) == 0
    assert seen == [receipt.job_id]


def test_resume_runs_one_effect_when_cli_tui_and_delayed_worker_compete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    backend = launcher(None, True, authority=authority)
    backend.store.initialize()
    source = tmp_path / "test.gguf"
    source.write_bytes(gguf("tiny"))
    receipt = queue_import(backend, source, "one")
    gate = Barrier(3, timeout=8)
    outcomes: list[JobState] = []

    def worker(key: str, revision: int) -> None:
        gate.wait()
        outcomes.append(backend.run_worker(key, revision).state)

    monkeypatch.setattr(type(backend), "_worker_command", lambda _: ("isolated",))
    monkeypatch.setattr(Detached, "__call__", lambda _, key, rev: worker(key, rev))

    async def recover(ui: LauncherApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            await select_workspace(pilot, ui, Workspace.JOBS)
            await ui.workers.wait_for_complete()
            await pilot.press("enter")
            await ui.workers.wait_for_complete()
            assert isinstance(ui.screen, JobDetail)
            args = ["--offline", "--json", "jobs", "resume", receipt.job_id]
            delayed = asyncio.to_thread(worker, receipt.job_id, 1)
            cli = asyncio.to_thread(main, args, authority=authority)
            _, status, _ = await asyncio.gather(delayed, cli, pilot.press("u"))
            await ui.workers.wait_for_complete()
            assert status == 0

    monkeypatch.setattr(LauncherApp, "run", lambda self: asyncio.run(recover(self)))

    assert main(["--offline", "tui"], authority=authority) == 0

    assert len(outcomes) == 3
    assert set(outcomes) <= {JobState.RUNNING, JobState.SUCCEEDED}
    (job,) = backend.jobs.recent()
    assert job.id == receipt.job_id
    assert job.state == JobState.SUCCEEDED
    with backend.store.read() as db:
        assert db.execute("SELECT count(intent) FROM steps").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM resources WHERE kind='model'").fetchone()[0] == 1


@pytest.mark.layout
def test_generate_detects_stale_navigation_without_rewriting_it(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/generate_ui_graph.py"
    command = [sys.executable, str(script), "--output", str(tmp_path)]
    subprocess.run(command, cwd=tmp_path, timeout=10, check=True)
    actions = (tmp_path / "actions.md").read_text()
    graph = tmp_path / "navigation.md"
    text = graph.read_text()
    assert all(item.id in actions for item in ACTIONS)
    assert any(
        line.startswith("    v_jobs -->|") and line.endswith("| v_job")
        for line in text.splitlines()
    )
    assert not any(
        line.startswith("    v_shell -->|") and line.endswith("| v_job")
        for line in text.splitlines()
    )
    for source, action, destination in edges():
        assert f"| {source} | {action} | {destination} |" in text
    assert "| import_gguf | import_gguf.use_model | editor |" in text
    assert "| editor | editor.back | import_gguf |" not in text
    graph.write_text("stale")

    result = subprocess.run([*command, "--check"], cwd=tmp_path, timeout=10, check=False)

    assert result.returncode == 1
    assert graph.read_text() == "stale"


def profile(tmp_path: Path, engine: Engine) -> Launcher:
    backend = start(tmp_path, engine)
    catalog = Catalog(backend.store, backend.store.identity())
    catalog.publish((Resource("one", Kind.PROFILE, "CPU fixture", "{}"),))
    return backend


def test_prepare_matches_cli_and_recovers_one_approved_job_after_restart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = Engine()
    backend = profile(tmp_path, engine)
    authority = backend.store.authority
    scheduled: list[tuple[str, int]] = []
    ops = backend.operations(spawn=lambda key, rev: scheduled.append((key, rev)))
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
        assert main(["--json", "prepare", "one", "--dry-run"], authority=authority) == 0
    preview = json.loads(capsys.readouterr().out)["result"]

    async def submit() -> Receipt:
        ui = LauncherApp(backend, operations=ops)
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("p")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            screen = ui.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission is not None
            review = screen.submission.review
            assert preview == json.loads(json.dumps({**asdict(review), "digest": review.digest}))
            summary = " ".join(rendered(ui).split())
            assert "Download Size 15 B" in summary
            assert "Disk peak 155 B" in summary
            assert "Approve preparation" in summary
            await pilot.press("s")
            assert "Technical details" in rendered(ui)
            assert "Approve preparation" not in rendered(ui)
            assert "Missing optional input" in str(screen.evidence.content)
            assert "mtp: mtp / disabled" in str(screen.evidence.content)
            await pilot.press("s")
            assert ui.focused is screen.query_one("#review-back")
            await pilot.press("tab")
            assert ui.focused is screen.query_one("#review-prepare")
            await pilot.resize_terminal(79, 23)
            await pilot.press("enter")
            await pilot.resize_terminal(80, 24)
            assert not backend.jobs.recent()
            assert ui.screen.id == "review"
            assert "Approve preparation" in rendered(ui)
            await pilot.click("#review-prepare", times=2)
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert screen.receipt is not None
            assert scheduled == [(screen.receipt.job_id, 1)]
            await pilot.press("j")
            await ui.workers.wait_for_complete()
            detail = ui.screen
            assert isinstance(detail, JobDetail)
            assert detail.job is not None
            assert detail.job.id == screen.receipt.job_id
            return screen.receipt

    receipt = asyncio.run(submit())

    restarted = launcher(None, False, authority=authority, preparation=engine)
    job = restarted.run_worker(*scheduled[0])
    assert job.state == JobState.SUCCEEDED
    assert job.review.digest == preview["digest"]
    assert [work.step.target for work in engine.attempts] == ["projector", "image", "packed"]
    assert restarted.jobs.recent() == (job,)
    args = ["--json", "jobs", "submission", receipt.submission_id]
    assert main(args, authority=authority) == 0
    recovered = json.loads(capsys.readouterr().out)["result"]
    assert recovered["job_id"] == receipt.job_id
    assert recovered["disposition"] == "succeeded"


@pytest.mark.parametrize("cleared", [False, True])
def test_check_submission_recovers_committed_receipt_after_lost_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleared: bool
) -> None:
    backend = profile(tmp_path, Engine())
    ops = backend.operations(spawn=lambda *_: None)
    admissions: list[Receipt] = []
    approve = Controls.approve

    def lose(self: Controls, review: Review, submission_id: str) -> Receipt | Review:
        receipt = approve(self, review, submission_id)
        assert isinstance(receipt, Receipt)
        admissions.append(receipt)
        if cleared:
            job = backend.jobs.cancel(receipt.job_id, 1)
            backend.jobs.clear(job.id, job.revision)
        raise Problem(Reason.UNCERTAIN, "Response lost")

    monkeypatch.setattr(Controls, "approve", lose)

    async def recover() -> None:
        ui = LauncherApp(backend, operations=ops)
        async with ui.run_test(size=(120, 30)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("p")
            await ui.workers.wait_for_complete()
            await pilot.click("#review-prepare")
            await ui.workers.wait_for_complete()
            await pilot.press("escape", "p")
            await ui.workers.wait_for_complete()
            assert "Check submission" in rendered(ui)
            await pilot.press("k")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            result = rendered(ui)
            assert admissions[0].job_id in result
            assert "Approve" not in result
            assert ("History cleared" in result) == cleared
            assert ("View job" in result) != cleared

    asyncio.run(recover())

    (receipt,) = admissions
    confirmed = ops.inspect_submission(receipt.submission_id)
    assert confirmed is not None
    assert confirmed.history_cleared == cleared
    assert confirmed.job_id == receipt.job_id


def test_retry_failed_uses_only_failed_image_with_real_job_and_recalculated_costs(
    tmp_path: Path,
) -> None:
    engine = Engine(fail="image")
    backend = profile(tmp_path, engine)
    original = backend.run_worker(admit(backend).job_id, 1)
    engine.fail = ""
    ops = backend.operations(spawn=lambda *_: None)

    async def retry() -> str:
        ui = LauncherApp(backend, operations=ops)
        async with ui.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, ui, Workspace.JOBS)
            await pilot.press("enter", "f")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert "Transfer: 0 B" in rendered(ui)
            assert "Peak disk: 125 B" in rendered(ui)
            assert backend.jobs.recent() == (original,)
            assert await pilot.click("#review-retry")
            await wait_until(pilot, lambda: "View job" in rendered(ui), "admitted retry job")
            await pilot.press("j")
            await wait_until(
                pilot,
                lambda: isinstance(ui.screen, JobDetail) and ui.screen.job is not None,
                "retry job details",
            )
            detail = ui.screen
            assert isinstance(detail, JobDetail)
            assert detail.job is not None
            assert detail.job.attempt == 2
            return detail.job.id

    job = backend.run_worker(asyncio.run(retry()), 1)

    assert job.state == JobState.SUCCEEDED
    assert [step.target for step in job.review.steps] == ["image"]
    assert [work.step.target for work in engine.attempts] == ["projector", "image", "image"]


def test_prepare_requires_changed_review_when_feature_is_disabled_before_approval(
    tmp_path: Path,
) -> None:
    engine = Engine()
    backend = profile(tmp_path, engine)
    ops = backend.operations(spawn=lambda *_: None)

    async def revise() -> None:
        ui = LauncherApp(backend, operations=ops)
        async with ui.run_test(size=(120, 30)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("p")
            await ui.workers.wait_for_complete()
            engine.vision = False
            await pilot.click("#review-prepare", times=2)
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert "View changes" in rendered(ui)
            assert "Approve preparation" not in rendered(ui)
            assert not backend.jobs.recent()
            await pilot.press("v")
            changes = rendered(ui)
            assert "Technical details" in changes
            assert "Download size: 15 B → 0 B" in changes
            assert "Approve preparation" not in changes
            assert not backend.jobs.recent()
            await pilot.press("escape")
            assert ui.focused is ui.screen.query_one("#review-back")
            amended = " ".join(rendered(ui).split())
            assert "Approve preparation" in amended
            assert "Download Size 0 B" in amended
            assert "Download asset" not in amended
            assert not backend.jobs.recent()
            await pilot.click("#review-prepare")
            await ui.workers.wait_for_complete()

    asyncio.run(revise())

    (job,) = backend.jobs.recent()
    assert dict(job.review.facts)["transfer_bytes"] == 0
    assert [step.kind for step in job.review.steps] == ["build-image", "convert"]
    assert not engine.attempts


@pytest.mark.parametrize(("family", "index"), [("strata", 1), ("tabbyapi", 2)])
def test_build_reviews_only_the_chosen_release_without_a_profile(
    tmp_path: Path, family: str, index: int
) -> None:
    engine = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=engine
    )
    backend.store.initialize()
    service = backend.runtimes()
    chosen = next(r for r in service.releases() if r.runtime.family == family)
    scheduled: list[str] = []
    ops = backend.operations(spawn=lambda key, _: scheduled.append(key))
    preview = ops.preview(Request("runtimes.build", chosen.id), backend.observe(Workspace.RUNTIMES))

    async def build() -> None:
        ui = LauncherApp(backend, operations=ops, profiles=backend.editor(), runtimes=service)
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Build v2.10.1" in rendered(ui), "first decision")
            await pilot.press(*(["down"] * index))
            await wait_until(
                pilot,
                lambda: f"Build {chosen.runtime.release}" in rendered(ui),
                "chosen release decision",
            )
            screen = ui.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission is not None
            assert screen.submission.review == preview
            assert "Approve build" not in rendered(ui)
            assert "Approve preparation" not in rendered(ui)
            assert ui.focused is screen.query_one("#build-releases")
            assert not scheduled
            await pilot.click("#review-build", times=2)
            await wait_until(pilot, lambda: "Queued" in rendered(ui), "queued build")
            assert ui.screen is screen
            await pilot.press("escape")
            await wait_until(pilot, lambda: len(ui.screen_stack) == 1, "return to Profiles")
            assert ui.table.scope == Workspace.PROFILES
            await wait_until(pilot, lambda: ui.focused is ui.table, "restored inventory")

    asyncio.run(build())

    (key,) = scheduled
    assert backend.run_worker(key, 1).state == JobState.SUCCEEDED
    assert engine.effects == ["build"]
    assert ("profiles", "shell.packaged", "review") in edges()
    assert ("runtimes", "shell.build", "review") in edges()
    assert ("runtimes", "shell.versions", "review") in edges()
    assert ("picker", "picker.choose", "review") in edges()
    assert ("review", "review.back", "picker") in edges()
