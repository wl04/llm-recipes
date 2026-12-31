import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Static

from llm_recipes import bootstrap
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected
from tests.instances.test_providers import configured
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.runtimes.test_versions import versions
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.parametrize(
    ("family", "setting", "role"),
    [("strata", "vision", "projector"), ("strata", "mtp", "mtp"), ("tabbyapi", "draft", "draft")],
)
def test_prepare_distinguishes_missing_from_disabled_assets_in_cli_and_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, setting: str, role: str
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, family, run, monkeypatch)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    disabled = call(tmp_path, "prepare", profile.id)
    before = json.loads(dict(disabled["facts"])["resources"])
    assert [row["state"] for row in before if row["role"] == role] == ["disabled"]
    draft = replace(profile.draft, settings=((setting, True),))
    backend.profiles().edit(profile.id, 1, draft)

    review = call(tmp_path, "prepare", profile.id)

    resources = json.loads(dict(review["facts"])["resources"])
    (asset,) = [row for row in resources if row["role"] == role]
    assert asset["state"] == "missing"
    assert asset["reason"]
    assert asset["remedy"]
    assert any(asset["remedy"] in item for item in review["blockers"])
    app = ui(backend)
    jobs = backend.jobs.recent()

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: "Blocked" in rendered(app), "missing asset")
            assert app.profile_flow
            assert app.profile_flow.decision.prepare
            assert app.profile_flow.decision.prepare.review.digest == review["digest"]
            assert app.profile_flow.attempt is None
            assert review["blockers"][0] in " ".join(rendered(app).split())
            assert "Enter Edit profile" in rendered(app)
            assert not app.screen.query_one("#shell-prepare").display

            await pilot.press("p", "i")
            await settle(pilot)
            evidence = str(app.screen.query_one("#profile-facts", Static).content)
            assert f"{role}: {asset['key']} / missing" in evidence
            assert asset["remedy"] in evidence

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert not run.effects


@pytest.mark.parametrize(
    ("family", "setting", "role"),
    [("strata", "vision", "projector"), ("strata", "mtp", "mtp"), ("tabbyapi", "draft", "draft")],
)
def test_verify_preserves_missing_asset_remedy_and_blocks_cli_and_runtime_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, setting: str, role: str
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, family, run, monkeypatch)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    draft = replace(profile.draft, settings=((setting, True),))
    backend.profiles().edit(profile.id, 1, draft)
    plain = call(tmp_path, "prepare", profile.id)
    resources = json.loads(dict(plain["facts"])["resources"])
    (missing,) = [item for item in resources if item["role"] == role]

    review = call(tmp_path, "prepare", profile.id, "--verify", profile.id)

    assert missing in json.loads(dict(review["facts"])["resources"])
    assert any(missing["remedy"] in text for text in review["blockers"])

    async def exercise() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter")
            assert await pilot.click("#verify-profiles", offset=(1, 0))
            await pilot.press("g")
            await settle(pilot)
            screen = app.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission
            assert screen.submission.review.digest == review["digest"]
            assert missing["remedy"] in str(screen.body.content)
            assert f"{role}: {missing['key']} / missing" in str(screen.evidence.content)
            assert not screen.query_one("#review-build_verify").display

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("blocked", [False, True])
def test_prepare_skips_submission_when_cached_outputs_leave_no_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], blocked: bool
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    request = Request("prepare", profile.id)
    seed = approve(backend, preview(backend, request), "seed")
    assert backend.run_worker(seed, 1).state == JobState.SUCCEEDED
    saved = backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Cached"))
    if blocked:
        monkeypatch.setattr(Hardware, "memory", lambda _: None)
    review = preview(backend, request)
    assert not review.steps
    assert bool(review.blockers) is blocked
    jobs, effects = backend.jobs.recent(), tuple(run.effects)
    app = mounted_editor(backend, monkeypatch, "dark")

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            action = "Enter Edit profile" if blocked else "Enter Start Cached"
            await wait_until(pilot, lambda: action in rendered(app), action)
            text = capture_frame(
                app,
                tmp_path,
                "dark",
                "P06" if blocked else "P07",
                saved.draft.name,
                f"r{saved.revision}",
                action,
            )
            assert not app.screen.query_one("#shell-prepare").display
            assert app.profile_flow
            if blocked:
                assert "host: missing or stale capacity" in text
                assert not app.screen.query_one("#shell-start").display
                assert app.profile_flow.attempt is None
            else:
                assert "Proposed 127.0.0.1:5190" in text
                assert saved.draft.device in text
                assert app.profile_flow.attempt
                assert app.profile_flow.attempt.review == preview(
                    backend, Request("instances.start", saved.id)
                )

            await pilot.press("p", "i")
            await settle(pilot)
            assert "Read only" in rendered(app)
            assert "to approve" not in rendered(app)
            await pilot.press("escape")
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            await wait_until(pilot, lambda: action in rendered(app), action)
            assert app.table.has_focus
            if not blocked:
                changed = backend.profiles().edit(
                    saved.id, saved.revision, replace(saved.draft, served_id="updated-api")
                )
                app.refresh_inventory(manual=True)
                await wait_for_profile(pilot, app, changed.id, changed.revision)
                await wait_until(pilot, lambda: action in rendered(app), "updated Start review")
                assert "Model ID updated-api" in rendered(app)
                assert "Model ID local-api" not in rendered(app)

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert tuple(run.effects) == effects


@pytest.mark.parametrize("before_inspection", [True, False])
def test_prepare_refuses_replacement_gpu_when_pci_address_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_inspection: bool
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    jobs = backend.jobs.recent()
    app = ui(backend)

    def replace_gpu() -> None:
        monkeypatch.setattr(Hardware, "gpus", lambda _: (replace(DEVICE, unique_id=43),))

    async def exercise() -> None:
        if before_inspection:
            replace_gpu()
        async with app.run_test(size=(80, 24)) as pilot:
            if not before_inspection:
                await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
                assert profile.draft.device in rendered(app)
                replace_gpu()
                assert await pilot.click("#shell-prepare")

            await wait_until(
                pilot, lambda: "Review the selected GPU again" in rendered(app), "GPU refusal"
            )
            assert not app.screen.query_one("#shell-prepare").display
            assert not app.screen.query_one("#shell-start").display

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert backend.profiles().get(profile.id) == profile
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_requires_new_decision_when_verified_base_disappears(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External(base=True)
    backend, profile = selected(tmp_path, run)
    app = ui(backend)
    request = Request("prepare", profile.id)
    original = preview(backend, request)
    assert [step.kind for step in original.steps] == ["build-image", "convert"]
    jobs = backend.jobs.recent()

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            assert "Download base" not in rendered(app)
            run.base = False

            assert await pilot.click("#shell-prepare")
            await wait_until(pilot, lambda: "Review changes" in rendered(app), "changed plan")
            assert not app.screen.query_one("#shell-prepare").display
            await pilot.press("p")
            assert backend.jobs.recent() == jobs
            assert await pilot.click("#shell-profile_changes")
            await settle(pilot)
            evidence = str(app.screen.query_one("#profile-facts", Static).content)
            assert "Review changed (- previous, + proposed)" in evidence
            assert "pull-base" in evidence
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "revised plan")
            assert "Download base" in rendered(app)
            assert app.table.has_focus
            assert backend.jobs.recent() == jobs
            updated = preview(backend, request)
            assert [step.kind for step in updated.steps] == ["pull-base", "build-image", "convert"]
            assert await pilot.click("#shell-prepare")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "revised Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.review == updated

    asyncio.run(exercise())
    assert not run.effects
