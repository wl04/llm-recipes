import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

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

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            screen = app.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission
            assert screen.submission.review.digest == review["digest"]
            assert asset["remedy"] in str(screen.body.content)
            assert f"{role}: {asset['key']} / missing" in str(screen.evidence.content)
            assert not screen.query_one("#review-prepare").display

    asyncio.run(exercise())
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
            await settle(pilot)
            assert await pilot.click("#shell-prepare")
            await settle(pilot)

            text = capture_frame(app, tmp_path, "dark", "P06", "Back", saved.draft.device)
            assert "Approve preparation" not in text
            assert not app.screen.query_one("#review-prepare").display
            if blocked:
                assert "Blocked: host: missing or stale capacity" in text
                assert "No preparation needed" not in text
            else:
                assert "No preparation needed" in text
                assert "Blocked" not in text
                assert "Review start" in text
            assert saved.id in text
            assert f"r{saved.revision}" in text
            await pilot.press("s")
            assert "Read only" in rendered(app)
            assert "to approve" not in rendered(app)
            await pilot.press("escape", "enter")
            await settle(pilot)
            assert app.table.selected
            assert app.table.selected.key == saved.id
            assert app.table.selected.revision == str(saved.revision)
            if not blocked:
                assert app.query_one("#shell-details").has_class("-recommended")
                assert "No preparation needed" in rendered(app)
                changed = backend.profiles().edit(
                    saved.id, saved.revision, replace(saved.draft, port=5191)
                )
                app.refresh_inventory(manual=True)
                await settle(pilot)
                assert app.table.selected.revision == str(changed.revision)
                assert app.query_one("#shell-details").has_class("-recommended")
                assert "No preparation needed" not in rendered(app)

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert tuple(run.effects) == effects


@pytest.mark.parametrize("before_open", [True, False])
def test_prepare_refuses_replacement_gpu_when_pci_address_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_open: bool
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            if not before_open:
                await pilot.press("p")
                await settle(pilot)
                assert profile.draft.device in rendered(app)
            monkeypatch.setattr(Hardware, "gpus", lambda _: (replace(DEVICE, unique_id=43),))

            if before_open:
                await pilot.press("p")
            else:
                assert await pilot.click("#review-prepare")
            await settle(pilot)

            assert "Review the selected GPU again" in rendered(app)
            assert not app.screen.query_one("#review-prepare").display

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
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            assert "Download base" not in rendered(app)
            run.base = False

            assert await pilot.click("#review-prepare")
            await settle(pilot)

            assert backend.jobs.recent() == jobs
            assert "Approve preparation" not in rendered(app)
            assert await pilot.click("#review-changes")
            assert "Technical details" in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            assert "Download base" in rendered(app)
            assert app.focused is app.screen.query_one("#review-back")
            updated = preview(backend, request)
            assert [step.kind for step in updated.steps] == ["pull-base", "build-image", "convert"]
            assert await pilot.click("#review-prepare")
            await settle(pilot)
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.review == updated

    asyncio.run(exercise())
    assert not run.effects
