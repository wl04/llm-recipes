"""Build decisions stay visible and safe as the review reflows."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.geometry import Region
from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External, Hardware
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import (
    check_bar,
    check_review_recommendation,
    click_action,
    rendered,
)
from tests.tui.waits import wait_until


@pytest.mark.layout
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_build_keeps_the_exact_release_and_visible_decision_when_resized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    external = External(base=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    release = next(row for row in backend.runtimes().releases() if row.runtime.family == "radiance")
    app = ui(backend)
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use options")
            await pilot.press("down", "down", "enter")
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "runtime workspace")
            review = app.screen
            assert isinstance(review, ReviewScreen)
            releases = review.query_one("#build-releases", OptionList)
            field = review.query_one("#build-filter", Input)
            assert releases.has_focus
            await pilot.press("/")
            assert field.has_focus
            await pilot.press(*"rad", "enter")

            for width, height in (
                (80, 24),
                (120, 24),
                (119, 24),
                (120, 29),
                (120, 30),
                (160, 24),
                (160, 45),
                (216, 56),
                (80, 24),
            ):
                await pilot.resize_terminal(width, height)
                await wait_until(
                    pilot, lambda: "Enter Build v2.10.1" in rendered(app), "visible build decision"
                )

                assert releases.has_focus
                assert field.value == "rad"
                assert releases.option_count == 1
                assert releases.highlighted == 0
                assert review.submission is not None
                assert review.submission.review.target == release.id
                panel = review.query_one("#build-content").region
                summary = review.query_one("#review-summary").region
                inventory = review.query_one("#release-list").region
                subject = review.query_one("#build-subject").region
                if width >= 120:
                    assert inventory.right + 3 == panel.x == subject.x
                    assert inventory.y == subject.y
                    assert inventory.bottom == panel.bottom
                    assert abs(inventory.width - panel.width) <= 1
                    assert inventory.x == width - panel.right
                else:
                    assert inventory.bottom < subject.y < panel.y
                    assert inventory.width == panel.width >= width - 16
                    assert panel.x == (width - panel.width) // 2
                    assert releases.region.bottom <= summary.y
                assert inventory.contains_region(field.region)
                assert inventory.contains_region(releases.region)
                assert releases.region.height >= 1
                assert panel.contains_region(summary)
                assert field.region.bottom <= releases.region.y
                assert panel.bottom <= review.bar.region.y
                assert review.bar.region.bottom == height
                assert review.viewport.max_scroll_x == review.viewport.max_scroll_y == 0
                assert review.query_one("#review-build").region.y == height - 1
                text = " ".join(check_bar(app).split())
                assert "Build requirements" in text
                assert "daemon-a" not in text
                assert "Radiance v2.10.1" in text
                assert "Enter Build v2.10.1" in text
                for label in ("Download", "Disk", "Docker", "Ready"):
                    assert label in text
                assert release.runtime.bundle not in text
                assert "Approve" not in text
                assert review.receipt is None
            assert app.screen is review

            await pilot.press("escape")
            assert not field.display
            assert app.screen is review
            await select_workspace(pilot, app, Workspace.PROFILES)
            assert app.focused is app.first_use

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not external.effects


@pytest.mark.layout
def test_build_keeps_filtered_strata_visible_and_clickable_when_narrowed(tmp_path: Path) -> None:
    from tests.tui.reviews.test_proposal_c import caption_cell

    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "release list")
            await pilot.press("/", *"str", "enter")
            choices = app.screen.query_one("#build-releases", OptionList)
            for size in ((120, 30), (80, 24), (120, 24)):
                await pilot.resize_terminal(*size)
                await wait_until(pilot, lambda: "Enter Build v0.2.33" in rendered(app), "Strata")
                cell = caption_cell(app.export_screenshot(), "Strata", choices.region)
                assert app.screen.get_widget_at(*cell)[0] is choices
                assert await pilot.click(choices, offset=(1, 0))
                assert choices.has_focus
                assert choices.highlighted == 0
                assert "build downloads unknown" in rendered(app)
                assert not run.effects

    asyncio.run(exercise())
    assert not backend.jobs.recent()


async def open_advanced_build(app: LauncherApp, pilot: Pilot[None]) -> ReviewScreen:
    await select_workspace(pilot, app, Workspace.RUNTIMES)
    await wait_until(pilot, lambda: "Radiance" in rendered(app), "release list")
    assert await click_action(pilot, "#review-runtime_advanced")
    await wait_until(pilot, lambda: "Choose version" in rendered(app), "advanced runtime actions")
    await pilot.press("v", "enter")
    await wait_until(pilot, lambda: "Build only" in rendered(app), "selected release")
    await pilot.press("b")
    await wait_until(pilot, lambda: "Approve build" in rendered(app), "advanced build review")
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
            review = await open_advanced_build(app, pilot)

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
            review = await open_advanced_build(app, pilot)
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
                assert app.screen.id == "versions"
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
            review = await open_advanced_build(app, pilot)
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
            review = await open_advanced_build(app, pilot)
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
