"""Build decisions stay visible and safe as the review reflows."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.geometry import Region
from textual.pilot import Pilot

from llm_recipes.bootstrap import launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External, Hardware
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_review_recommendation, rendered
from tests.tui.waits import wait_until


async def open_build(app: LauncherApp, pilot: Pilot[None]) -> ReviewScreen:
    await wait_until(pilot, lambda: app.focused is app.first_use, "first-use options")
    await pilot.press("enter")
    await wait_until(pilot, lambda: "Pinned base required" in rendered(app), "plan")
    await pilot.press("enter")
    await wait_until(pilot, lambda: "Approve build" in rendered(app), "build review")
    review = app.screen
    assert isinstance(review, ReviewScreen)
    return review


def test_build_review_keeps_decision_panels_visible_when_resized(tmp_path: Path) -> None:
    backend = launcher(
        None,
        False,
        authority=tmp_path / "authority",
        host=Hardware(tmp_path),
        run=External(base=False),
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            review = await open_build(app, pilot)

            for size, changes, costs in (
                ((80, 24), Region(2, 5, 76, 7), Region(2, 13, 76, 7)),
                ((120, 30), Region(4, 5, 54, 9), Region(61, 5, 54, 9)),
                ((160, 45), Region(8, 6, 70, 9), Region(81, 6, 70, 9)),
            ):
                await pilot.resize_terminal(*size)

                assert review.query_one("#build-effects-panel").region == changes
                assert review.query_one("#build-costs-panel").region == costs
                assert review.viewport.max_scroll_y == 0
                assert app.focused is review.query_one("#review-back")
                text = rendered(app)
                assert "No model will start or run tests." in text
                assert "Direct · rechecked at execution" in text
                assert "Wrap the pinned Radiance base image" in text

            await pilot.press("tab")
            approval = review.query_one("#review-build")
            assert app.focused is approval
            await pilot.press("s")
            for size, panel in (
                ((80, 24), Region(2, 5, 76, 13)),
                ((120, 30), Region(13, 5, 94, 21)),
                ((160, 45), Region(33, 6, 94, 21)),
            ):
                await pilot.resize_terminal(*size)

                assert review.viewport.region == panel
                assert review.viewport.max_scroll_x == 0
                assert app.focused is review.query_one("#review-expand")
                assert not approval.display
                assert "--network=none" in rendered(app)

            await pilot.press("s")
            assert app.focused is review.query_one("#review-back")
            assert review.viewport.scroll_y == 0
            assert "Technical details" not in rendered(app)

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
@pytest.mark.parametrize("exit_keys", [("enter",), ("shift+tab", "enter")])
def test_hide_details_prevents_approval_when_enter_repeats(
    tmp_path: Path, size: tuple[int, int], exit_keys: tuple[str, ...]
) -> None:
    backend = launcher(
        None,
        False,
        authority=tmp_path / "authority",
        host=Hardware(tmp_path),
        run=External(base=False),
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            review = await open_build(app, pilot)
            await pilot.press("tab")
            assert app.focused is review.query_one("#review-build")

            await pilot.press("s", *exit_keys)
            assert app.focused is review.query_one("#review-back")
            await pilot.press("enter")

            # Textual can suppress the second press on the same Back button.
            if app.screen is review:
                assert exit_keys == ("shift+tab", "enter")
                assert app.focused is review.query_one("#review-back")
                assert not review.evidence.display
            else:
                assert "Packaged runtimes" in rendered(app)
            assert review.receipt is None

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize("mono", [False, True])
def test_build_review_shows_first_blocker_when_revised_work_needs_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mono: bool
) -> None:
    if mono:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    backend = launcher(
        None,
        False,
        authority=tmp_path / "authority",
        host=Hardware(tmp_path),
        run=External(base=False),
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            review = await open_build(app, pilot)
            assert review.submission
            blocked = replace(review.submission.review, blockers=("Disk limit exceeded",))

            review.show_review(blocked)
            await wait_until(pilot, lambda: "View changes" in rendered(app), "revised decision")
            assert app.no_color == mono
            check_review_recommendation(app, "#review-changes")

            text = rendered(app)
            assert "Blocked: Disk limit exceeded" in text
            assert "Approve build" not in text
            assert "No model will start or run tests." in text
            assert review.viewport.max_scroll_y == 0

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_build_review_keeps_safety_hint_visible_after_wrapped_daemon_change(tmp_path: Path) -> None:
    backend = launcher(
        None,
        False,
        authority=tmp_path / "authority",
        host=Hardware(tmp_path),
        run=External(base=False),
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            review = await open_build(app, pilot)
            assert review.submission
            original = review.submission.review
            facts = dict(original.facts)
            identity = json.loads(str(facts["identity"]))
            engine = json.loads(identity["engine"])
            identity["build_mode"] = (
                "Build the packaged release using the verified inputs and the pinned base image."
            )
            for digit in ("1", "2"):
                engine["daemon"] = digit * 36
                identity["engine"] = json.dumps(engine)
                facts["identity"] = json.dumps(identity)
                review.show_review(replace(original, facts=tuple(facts.items())))
                await pilot.pause()

            await pilot.press("v", "escape")

            text = rendered(app)
            assert "Approve build" in text
            assert "Docker daemon" in text
            assert "No model will start or run tests." in text
            assert review.viewport.max_scroll_y == 0

    asyncio.run(exercise())
    assert not backend.jobs.recent()
