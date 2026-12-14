"""Installed runtime inventory does not depend on the personal library or a checkout."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from runtime_inventory import observe_runtime_inventory
from test_tui import RECIPE


def test_observe_runtime_inventory_keeps_other_releases_when_catalog_is_missing(
    tmp_path: Path,
) -> None:
    app = tmp_path / "app"
    runtimes = app / "runtimes"
    base = runtimes / "radiance"
    release = base / "releases/v2.9.0"
    broken = base / "releases/v2.8.0"
    release.mkdir(parents=True)
    broken.mkdir()
    descriptor = {"adapter": "radiance", "engine": "radiance", "image": "radiance:2.9.0"}
    for directory in (base, release):
        (directory / "runtime.json").write_text(json.dumps(descriptor))
    (broken / "runtime.json").write_text("not json")

    observation = observe_runtime_inventory(app, ())

    assert [entry.runtime.locator for entry in observation.entries] == [
        "radiance/releases/v2.9.0",
        "radiance",
    ]
    assert not observation.entries[0].selections
    assert observation.warnings[0].startswith("radiance/releases/v2.8.0:")


def test_observe_runtime_inventory_identifies_effective_pin_outside_catalog(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    family = tmp_path / "trial/runtimes/exllamav3-tabbyapi"
    release = family / "releases/v1.6.7"
    release.mkdir(parents=True)
    (release / "runtime.json").write_text(
        '{"adapter":"tabbyapi","engine":"exllamav3","image":"exl:1.6.7"}'
    )
    image_id = "sha256:" + "a" * 64
    selection = replace(
        RECIPE,
        runtime="exllamav3-tabbyapi/releases/v1.6.7",
        runtime_directory=release,
        engine="exllamav3",
        image=image_id,
    )

    (entry,) = observe_runtime_inventory(app, (selection,)).entries

    assert entry.runtime.pins == release
    assert entry.runtime.image == "exl:1.6.7"
    assert entry.selections == ((selection.name, image_id),)


def test_inventory_does_not_offer_an_installed_tag_operation_for_an_adopted_only_pin(
    tmp_path: Path,
) -> None:
    import asyncio

    from runtime_inventory_tui import RuntimeInventoryScreen
    from textual.app import App
    from textual.widgets import Button, Static

    prefix = tmp_path / "prefix"
    installed = prefix / "app/runtimes/strata"
    adopted = tmp_path / "worktree/runtimes/strata"
    for runtime in (installed, adopted):
        runtime.mkdir(parents=True)
        (runtime / "runtime.json").write_text(
            '{"adapter":"strata","engine":"strata","image":"example/strata:pinned"}'
        )
    image = "sha256:" + "c" * 64
    recipe = replace(
        RECIPE,
        runtime="strata",
        runtime_directory=adopted,
        adapter="strata",
        engine="strata",
        image=image,
    )

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeInventoryScreen(prefix / "app", (recipe,), prefix=prefix)
            await app.push_screen(screen)
            text = screen.query_one("#runtime-inventory-text", Static)
            async with asyncio.timeout(5):
                while image not in str(text.content):
                    await pilot.pause()

            assert screen.query_one("#runtime-inventory-prepare", Button).disabled
            assert screen.query_one("#runtime-inventory-check", Button).disabled
            assert "Open its build in Jobs" in str(text.content)

    asyncio.run(scenario())


def test_open_inventory_does_not_inspect_docker_without_an_explicit_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from unittest.mock import Mock

    from textual.widgets import Button, Static, TabbedContent

    application = tmp_path / "app"
    runtime = application / "runtimes/radiance"
    runtime.mkdir(parents=True)
    (runtime / "runtime.json").write_text(
        '{"adapter":"radiance","engine":"radiance","image":"test/radiance:v2.9.0"}'
    )
    monkeypatch.setattr("tui.ROOT", application)
    inspect = Mock(side_effect=AssertionError("opening the inventory must not inspect Docker"))
    monkeypatch.setattr("runtime_inventory_tui.inspect_pinned_image", inspect)

    async def scenario() -> None:
        from test_tui import SilentApp

        app = SilentApp()
        async with app.run_test(size=(60, 20)) as pilot:
            app.query_one(TabbedContent).active = "runtimes"
            await pilot.pause()

            assert await pilot.click("#runtime-open-inventory")
            async with asyncio.timeout(5):
                while app.screen.query_one("#runtime-inventory-inspect", Button).disabled:
                    await pilot.pause()

            text = str(app.screen.query_one("#runtime-inventory-text", Static).content)
            assert "radiance (family base)" in text
            assert "Not checked" in text
            inspect.assert_not_called()

    asyncio.run(scenario())


def test_inventory_inspection_requires_refresh_when_descriptor_tag_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from unittest.mock import Mock

    from runtime_inventory_tui import RuntimeInventoryScreen
    from test_runtime_build import runtime_inputs
    from textual.app import App
    from textual.widgets import Button, Static

    runtime, pins = runtime_inputs(tmp_path)
    for directory in (runtime, pins):
        (directory / "runtime.json").write_text(
            '{"adapter":"radiance","engine":"radiance","image":"example:pinned"}'
        )
    lock = Path("container/versions.lock.json")
    (runtime / lock).write_text((pins / lock).read_text())
    inspect = Mock(side_effect=RuntimeError("a changed tag must not be inspected"))
    monkeypatch.setattr("runtime_inventory_tui.inspect_pinned_image", inspect)

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test() as pilot:
            screen = RuntimeInventoryScreen(tmp_path, ())
            await app.push_screen(screen)
            button = screen.query_one("#runtime-inventory-inspect", Button)
            async with asyncio.timeout(5):
                while button.disabled:
                    await pilot.pause()
            for descriptor in (pins / "runtime.json", runtime / "runtime.json"):
                updated = descriptor.read_text().replace("example:pinned", "example:new")
                descriptor.write_text(updated)

            assert await pilot.click("#runtime-inventory-inspect")
            text = screen.query_one("#runtime-inventory-text", Static)
            async with asyncio.timeout(5):
                while "Inspection unavailable" not in str(text.content):
                    await pilot.pause()

            assert "Reopen Runtimes" in str(text.content)
            inspect.assert_not_called()

    asyncio.run(scenario())
