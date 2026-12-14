"""Release-row actions in the Runtimes tab."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import runtime_build_plan as builds
import runtime_inventory_tui
from build_runtime import PinnedImageDecision
from runtime_build_jobs import BuildScope
from runtime_build_tui import RuntimeBuildView
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_tui import RECIPE
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, Input, Select, Static, TabbedContent, TabPane

STRATA = "v0.2.21"
LOCATOR = f"strata/releases/{STRATA}"


class InventoryApp(App[None]):
    def __init__(self, application: Path) -> None:
        super().__init__()
        self.application = application
        self.open_pinned = Mock()
        self.test_existing = Mock()

    def compose(self) -> ComposeResult:
        member = replace(
            RECIPE,
            runtime=LOCATOR,
            runtime_directory=self.application / "runtimes" / LOCATOR,
            adapter="strata",
            engine="strata",
        )
        with TabbedContent() as tabs, TabPane("Runtimes", id="runtimes"):
            yield RuntimeBuildView(
                self.application,
                tabs,
                open_build_job=Mock(),
                members=lambda: (member,) if member.runtime_directory.exists() else (),
                open_pinned_job=self.open_pinned,
                test_existing=self.test_existing,
            )


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_inventory_targets_member_pin_without_looking_upstream_on_navigation(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    forbidden = Mock(side_effect=AssertionError("navigation must not resolve or inspect images"))
    monkeypatch.setattr(builds, "plan_latest_build", forbidden)
    monkeypatch.setattr(runtime_inventory_tui, "inspect_pinned_image", forbidden)

    async def scenario() -> None:
        app = InventoryApp(runtime_checkout)
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.query_one("#runtime-inventory", DataTable)
            first = table.get_row_at(0)
            assert STRATA in str(first[0])
            assert first[1:] == ["Not checked", "1"]
            assert app.query_one("#runtime-release", Select).value == STRATA
            table.focus()
            await pilot.press("down")
            assert app.query_one("#runtime-family", Select).value == "comfyui"
            await pilot.press("up")
            assert app.query_one("#runtime-release", Select).value == STRATA
            forbidden.assert_not_called()
            assert await pilot.click("#runtime-inventory-test")
            app.test_existing.assert_called_once_with(
                BuildScope(runtime_checkout, prefix), "strata"
            )

    asyncio.run(scenario())


def test_inventory_reflects_explicit_inspection_of_selected_image_without_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = tmp_path / "app"
    runtime = application / "runtimes/radiance"
    runtime.mkdir(parents=True)
    (runtime / "runtime.json").write_text(
        '{"adapter":"radiance","engine":"radiance","image":"radiance:2.9.0"}'
    )
    image = "sha256:" + "f" * 64
    monkeypatch.setattr(
        runtime_inventory_tui, "plan_build", Mock(return_value=Mock(image="radiance:2.9.0"))
    )
    inspect = Mock(return_value=PinnedImageDecision("available", image, "Verified"))
    monkeypatch.setattr(runtime_inventory_tui, "inspect_pinned_image", inspect)

    async def scenario() -> None:
        app = InventoryApp(application)
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.query_one("#runtime-inventory", DataTable)
            assert table.get_row_at(0)[1] == "Not checked"
            for action in (
                "runtime-preview-build",
                "runtime-build-pinned",
                "runtime-inventory-test",
            ):
                assert not app.query_one(f"#{action}", Button).display
            for action in ("prepare", "check"):
                button = app.query_one(f"#runtime-inventory-{action}", Button)
                assert button.visible
                assert not button.disabled
            assert await pilot.click("#runtime-open-inventory")
            await app.workers.wait_for_complete()
            await pilot.pause()
            inspect.assert_not_called()
            assert await pilot.click("#runtime-inventory-inspect")
            await app.workers.wait_for_complete()
            text = str(app.screen.query_one("#runtime-inventory-text", Static).content)
            assert image in text
            assert str(runtime) in text
            await pilot.press("escape")
            assert table.get_row_at(0)[1] == "Available"

    asyncio.run(scenario())


def test_inventory_opens_exact_active_job_for_matching_installed_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = tmp_path / "app"
    runtime = application / "runtimes" / LOCATOR
    runtime.mkdir(parents=True)
    (runtime / "runtime.json").write_text(
        '{"adapter":"strata","engine":"strata","image":"strata:2.21"}'
    )
    active = Mock(
        locator=LOCATOR, tag="strata:2.21", unresolved=True, state="running", identifier="active"
    )
    other = Mock(
        locator=LOCATOR, tag="strata:old", unresolved=True, state="running", identifier="other"
    )
    monkeypatch.setattr("pinned_runtime_jobs.list_pinned_jobs", Mock(return_value=(other, active)))

    async def scenario() -> None:
        app = InventoryApp(application)
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.query_one("#runtime-inventory", DataTable)
            assert table.get_row_at(0)[1] == "Building"
            assert await pilot.click("#runtime-inventory-job")
            app.open_pinned.assert_called_once_with("active")

    asyncio.run(scenario())


def test_build_pinned_retains_inventory_target_when_checkout_is_supplied(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = runtime_checkout.parent / "prefix/app"
    runtime = application / "runtimes" / LOCATOR
    runtime.mkdir(parents=True)
    (runtime / "runtime.json").write_text(
        '{"adapter":"strata","engine":"strata","image":"strata:2.21"}'
    )
    plan = Mock(side_effect=ValueError("stop at preview"))
    monkeypatch.setattr(builds, "plan_exact_build", plan)

    async def scenario() -> None:
        app = InventoryApp(application)
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.query_one("#runtime-build-pinned", Button).disabled

            app.query_one("#runtime-source", Input).value = str(runtime_checkout)
            await pilot.pause()
            assert await pilot.click("#runtime-build-pinned")
            await app.workers.wait_for_complete()

            plan.assert_called_once_with(runtime_checkout, application.parent, "strata", STRATA)

    asyncio.run(scenario())
