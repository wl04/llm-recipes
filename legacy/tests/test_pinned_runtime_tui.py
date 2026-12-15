import asyncio
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pinned_runtime_jobs as pinned
import pytest
from test_pinned_runtime_jobs import LocalDocker
from test_pinned_runtime_jobs import installation as installation
from test_tui import SilentApp
from textual.widgets import Button, Select, Static, TabbedContent


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
@pytest.mark.parametrize("hide_progress", [False, True])
def test_prepare_pinned_review_guards_quit_and_reopens_job_without_checkout(
    installation: tuple[Path, LocalDocker],
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    hide_progress: bool,
) -> None:
    import paths
    import pinned_runtime_tui

    prefix, docker = installation
    docker.target = "sha256:" + "a" * 64
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(paths, "runtime_prefix", lambda: prefix)
    monkeypatch.setattr("tui.ROOT", prefix / "app")
    monkeypatch.setattr(
        pinned_runtime_tui,
        "preview_pinned_runtime",
        partial(pinned.preview_pinned_runtime, capture=docker.capture),
    )
    device_check = Mock(side_effect=AssertionError("preparation must not check the GPU"))
    monkeypatch.setattr(pinned_runtime_tui, "check_pinned_device", device_check)

    def prepare(
        review: pinned.PinnedRuntimeReview, *, on_job: Callable[[pinned.PinnedJob], None]
    ) -> pinned.PinnedJob:
        started.set()
        if not release.wait(8):
            raise ValueError("Test did not release preparation")
        return pinned.prepare_pinned_runtime(review, capture=docker.capture, on_job=on_job)

    monkeypatch.setattr(pinned_runtime_tui, "prepare_pinned_runtime", prepare)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=size) as pilot:
            app.query_one(TabbedContent).active = "runtimes"
            await pilot.pause()
            assert await pilot.click("#runtime-open-inventory")
            async with asyncio.timeout(5):
                while app.screen.query_one("#runtime-inventory-prepare", Button).disabled:
                    await pilot.pause()
            app.screen.query_one("#runtime-inventory-release", Select).focus()
            await pilot.press("enter", "end", "enter")
            assert await pilot.click("#runtime-inventory-prepare")
            screen = app.screen
            async with asyncio.timeout(5):
                while screen.query_one("#pinned-approve", Button).disabled:
                    await pilot.pause()
            assert docker.tag in str(screen.query_one("#pinned-details", Static).content)
            assert not started.is_set()
            await pilot.press("tab", "shift+tab")
            assert await pilot.click("#pinned-approve")
            try:
                assert await asyncio.to_thread(started.wait, 5)
                await pilot.press("q", "ctrl+q", "escape")
                assert app.screen is screen
                assert pinned.list_pinned_jobs(prefix) == ()
                if hide_progress:
                    assert await pilot.click("#pinned-view-job")
                    assert app.screen is not screen
                    await pilot.press("escape", "j")
                    assert app.query_one(TabbedContent).active == "dashboard-jobs"
                    await app.action_quit()
                    assert "running" in str(app.query_one("#status", Static).content)
            finally:
                release.set()
            if not hide_progress:
                async with asyncio.timeout(5):
                    while screen.query_one("#pinned-view-job", Button).disabled:
                        await pilot.pause()
                assert await pilot.click("#pinned-view-job")
            else:
                await asyncio.wait_for(app.workers.wait_for_complete(), 5)
                app.action_show_jobs()
            async with asyncio.timeout(5):
                while app.query_one("#jobs-history-open", Button).disabled:
                    await pilot.pause()
            assert app.query_one(TabbedContent).active == "dashboard-jobs"
            assert await pilot.click("#jobs-history-open")
            async with asyncio.timeout(5):
                while "Reused" not in str(
                    app.screen.query_one("#pinned-job-details", Static).content
                ):
                    await pilot.pause()
            device_check.assert_not_called()

    asyncio.run(scenario())


def test_pinned_review_requires_reload_after_inspection_failure_and_resize(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    import pinned_runtime_tui
    from textual.app import App

    prefix, docker = installation
    docker.unavailable = True
    monkeypatch.setattr(
        pinned_runtime_tui,
        "preview_pinned_runtime",
        partial(pinned.preview_pinned_runtime, capture=docker.capture),
    )

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(80, 24)) as pilot:
            screen = pinned_runtime_tui.PinnedRuntimeReviewScreen(prefix, "strata")
            await app.push_screen(screen)
            details = screen.query_one("#pinned-details", Static)
            approve = screen.query_one("#pinned-approve", Button)
            device = screen.query_one("#pinned-device", Button)
            async with asyncio.timeout(5):
                while "inspection-unavailable" not in str(details.content):
                    await pilot.pause()
            assert approve.disabled
            assert device.disabled
            assert pinned.list_pinned_jobs(prefix) == ()
            await pilot.resize_terminal(60, 20)
            docker.unavailable = False

            assert await pilot.click("#pinned-reload")
            async with asyncio.timeout(5):
                while approve.disabled:
                    await pilot.pause()

            assert str(approve.label) == "Build image"
            assert device.disabled
            assert pinned.list_pinned_jobs(prefix) == ()

    asyncio.run(scenario())


def test_pinned_review_runs_the_device_probe_only_on_explicit_action(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    import pinned_runtime_tui
    from runtime_inventory_tui import RuntimeInventoryScreen
    from textual.app import App

    prefix, docker = installation
    docker.target = "sha256:" + "a" * 64
    preview = partial(pinned.preview_pinned_runtime, capture=docker.capture)
    monkeypatch.setattr(pinned_runtime_tui, "preview_pinned_runtime", preview)
    probe = Mock(return_value=0)
    monkeypatch.setattr(pinned_runtime_tui, "check_pinned_device", probe)

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            inventory = RuntimeInventoryScreen(prefix / "app", (), prefix=prefix)
            await app.push_screen(inventory)
            check = inventory.query_one("#runtime-inventory-check", Button)
            async with asyncio.timeout(5):
                while check.disabled:
                    await pilot.pause()
            probe.assert_not_called()

            assert await pilot.click("#runtime-inventory-check")
            screen = app.screen
            assert isinstance(screen, pinned_runtime_tui.PinnedRuntimeReviewScreen)
            device = screen.query_one("#pinned-device", Button)
            async with asyncio.timeout(5):
                while device.disabled:
                    await pilot.pause()
            probe.assert_not_called()
            assert not screen.query_one("#pinned-approve", Button).display
            assert str(device.label) == "Run check"
            device.focus()
            await pilot.press("enter")
            status = screen.query_one("#pinned-status", Static)
            async with asyncio.timeout(5):
                while "passed" not in str(status.content):
                    await pilot.pause()
            probe.assert_called_once_with(preview(prefix, "strata/releases/v0.2.13-95-gdbb2d168"))
            assert pinned.list_pinned_jobs(prefix) == ()

    asyncio.run(scenario())
