"""Mounted acceptance checks for the B00, W01 and W03 workspace frames."""

import asyncio
from pathlib import Path
from threading import Event

import pytest
from textual.geometry import Region
from textual.pilot import Pilot
from textual.widgets import OptionList, Tabs

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Reason
from llm_recipes.tui.app import LauncherApp
from tests.instances.external import External, Hardware
from tests.tui.navigation import focus_control, select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.reviews.test_proposal_c import caption_cell, reference_palette, visible_evidence
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, Catalog, check_bar, rendered
from tests.tui.waits import wait_until

pytestmark = pytest.mark.layout


@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_workspaces_share_visible_headings_and_panel_captions_when_populated(
    size: tuple[int, int],
) -> None:
    catalog = Catalog()
    catalog.rows = (Row("desk", "1", "Desk", "Ready", "Fixture summary"),)
    app = LauncherApp(catalog)
    captions = {
        Workspace.MODELS: ("Models", "Models"),
        Workspace.PROFILES: ("Library", "Saved profiles"),
        Workspace.RUNTIMES: ("Runtimes", "Runtime families"),
        Workspace.INSTANCES: ("Instances", "Running"),
        Workspace.JOBS: ("Jobs", "Operations"),
    }

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            for scope, (title, inventory_caption) in captions.items():
                assert await pilot.click(app.tabs.get_tab(scope))
                assert app.tabs.active == scope
                await wait_until(pilot, lambda: not app.table.loading, f"{scope} inventory")

                pane = app.tabs.get_pane(scope)
                inventory = pane.query_one(".inventory").region
                selection = pane.query_one(".summary").region
                above_panels = Region(
                    pane.region.x, pane.region.y, pane.region.width, inventory.y - pane.region.y
                )
                snapshot = app.export_screenshot()
                caption_cell(snapshot, title, above_panels)
                caption_cell(snapshot, inventory_caption, inventory)
                caption_cell(snapshot, "Desk", selection)
                assert max(inventory.bottom, selection.bottom) <= app.bar.region.y
                check_bar(app, snapshot=snapshot)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("facts", "variant", "consumer"),
    [
        ((("variants", 1), ("Variant 1", "Q6_K"), ("profiles", 2)), "Q6_K", "2 profiles"),
        ((), "Unknown", "Unknown"),
    ],
)
def test_models_distinguishes_recorded_variant_and_consumer_facts_from_unknowns(
    facts: tuple[tuple[str, str | int], ...], variant: str, consumer: str
) -> None:
    catalog = Catalog()
    catalog.rows = (Row("a", "1", "Desk", "Registered", details=facts),)
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)

            svg = app.export_screenshot()
            pane = app.frames[Workspace.MODELS].summary.region
            for label, value in (("Variant", variant), ("Used by", consumer)):
                row = caption_cell(svg, label, pane)[1]
                area = Region(pane.x, row, pane.width, 1)
                caption_cell(svg, value, area)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_recent_jobs_distinguishes_the_target_from_recorded_step_progress(
    size: tuple[int, int],
) -> None:
    catalog = Catalog()
    catalog.rows = (
        Row("job-17", "1", "Copy", "Running", "Atlas Desk", (("steps", 6), ("completed", 4))),
    )
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)

            svg = app.export_screenshot()
            pane = app.frames[Workspace.JOBS].summary.region
            caption_cell(svg, "job-17", pane)
            for field, value in (("Target", "Atlas Desk"), ("Progress", "4 of 6 steps")):
                assert caption_cell(svg, field, pane)[1] == caption_cell(svg, value, pane)[1]

    asyncio.run(exercise())


@pytest.mark.parametrize("scope", [Workspace.PROFILES, Workspace.MODELS])
def test_workspace_requires_explicit_selection_when_a_failed_read_recovers_with_a_replacement(
    scope: Workspace,
) -> None:
    class InterruptedCatalog(Catalog):
        unavailable = False

        def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
            if self.unavailable:
                return Snapshot(scope, "", "", 5, problem=Reason.UNAVAILABLE, fresh=False)
            return super().observe(scope, subject)

    catalog = InterruptedCatalog()
    catalog.rows = (Row("a", "1", "Desk", "Ready"),)
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, scope)
            catalog.unavailable = True

            await pilot.press("r")
            await wait_until(pilot, lambda: "Refresh failed" in rendered(app), "failed read")

            assert "Last known · Desk" in rendered(app)
            assert app.table.selected is None
            await pilot.press("enter")
            assert len(app.screen_stack) == 1

            catalog.unavailable = False
            catalog.rows = (Row("b", "1", "Desk", "Ready"),)
            await pilot.press("r")
            await wait_until(pilot, lambda: "Selection lost" in rendered(app), "replaced row")

            assert app.table.selected is None
            await pilot.press("down")
            assert app.table.selected == catalog.rows[0]

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_first_use_names_the_runtime_task_in_the_fixed_menu(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    external = External(base=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            svg = app.export_screenshot()
            menu = app.first_use.content_region
            other_hints = (
                "Add a local model folder or files",
                "Choose a model and runtime",
                "Open a saved draft",
            )
            assert [caption_cell(svg, hint, menu)[1] for hint in other_hints] == [
                menu.y + offset for offset in (2, 4, 6)
            ]
            choices = app.query_one("#profiles .inventory").region
            device = app.query_one("#profiles .summary").region
            assert device.y == choices.bottom + 1
            assert (device.x, device.width) == (choices.x, choices.width)
            assert device.bottom < app.bar.region.y
            caption_cell(svg, "This device", device)
            assert "Enter Build a runtime" in check_bar(app, snapshot=svg)

            assert await pilot.click(app.first_use, offset=(3, 0))
            await wait_until(pilot, lambda: "Build v2.10.1" in rendered(app), "build decision")
            assert app.focused is app.screen.query_one("#build-releases")
            await pilot.press("escape")
            assert app.focused is app.first_use
            assert not external.effects
            assert not backend.jobs.recent()

            assert caption_cell(svg, "Build a runtime", menu)[1] == menu.y
            assert caption_cell(svg, "Use a packaged release without a model", menu)[1] == menu.y

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_profiles_show_a_contextual_hint_when_a_saved_profile_is_prepared(
    size: tuple[int, int],
) -> None:
    catalog = Catalog()
    catalog.rows = (
        Row(
            "desk",
            "1",
            "Desk",
            "Prepared",
            "Atlas Desk / Strata v0.2.33",
            (("service", "127.0.0.1:8080 / desk"), ("verification", "No launch evidence")),
            actions=("prepare", "start"),
        ),
    )
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: not app.first_read, "saved profile inventory")
            svg = app.export_screenshot()
            caption_cell(svg, "Desk", app.table.region)
            caption_cell(svg, "Prepared", app.table.region)

            bar = app.bar.region
            hint = Region(bar.x, bar.y, bar.width, 1)
            caption_cell(svg, "Prepared. Review the saved profile before starting.", hint)

    asyncio.run(exercise())


@pytest.fixture
def runtime_family_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LauncherApp:
    monkeypatch.delenv("NO_COLOR", raising=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    return ui(backend)


def test_first_use_help_paints_the_same_action_labels_as_the_menu(
    runtime_family_app: LauncherApp,
) -> None:
    app = runtime_family_app
    choices = (
        ("shell.packaged", "Build a runtime"),
        ("shell.import_gguf", "Import a model"),
        ("shell.new", "Create a profile"),
        ("shell.import", "Import a profile"),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            await pilot.press("?")
            await wait_until(pilot, lambda: app.screen.id == "help", "first-use Help")
            help_list = app.screen.query_one(OptionList)

            for action_id, label in choices:
                help_list.highlighted = next(
                    index
                    for index, option in enumerate(help_list.options)
                    if option.id == action_id
                )
                await pilot.pause()
                caption_cell(app.export_screenshot(), label, help_list.region)

    asyncio.run(exercise())


def test_first_use_keeps_only_the_highlighted_task_bold_when_focus_moves_to_tabs(
    runtime_family_app: LauncherApp,
) -> None:
    app = runtime_family_app

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            await pilot.press("down")
            await focus_control(pilot, app.tabs.query_one(Tabs))
            svg = app.export_screenshot()
            menu = app.first_use.content_region

            selected = caption_cell(svg, "Import a model", menu)
            unselected = caption_cell(svg, "Build a runtime", menu)
            assert app.screen.get_style_at(*selected).bold
            assert not app.screen.get_style_at(*unselected).bold

    asyncio.run(exercise())


async def click_runtimes_tab(pilot: Pilot[None], app: LauncherApp) -> None:
    await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
    assert await pilot.click(app.tabs.get_tab(Workspace.RUNTIMES))
    await wait_until(
        pilot,
        lambda: app.tabs.active == Workspace.RUNTIMES and not app.table.loading,
        "Runtimes workspace after pointer click",
    )
    assert app.table.scope == Workspace.RUNTIMES
    assert len(app.screen_stack) == 1


@pytest.mark.parametrize("size", PRINCIPAL)
def test_runtime_families_paint_the_reference_highlight_on_pointer_entry_in_dark_mode(
    runtime_family_app: LauncherApp, size: tuple[int, int]
) -> None:
    app = runtime_family_app
    app.theme = "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await click_runtimes_tab(pilot, app)
            point = caption_cell(app.export_screenshot(), "Radiance", app.table.region)
            style = app.screen.get_style_at(*point)

            assert app.focused is app.table
            assert style.bgcolor is not None
            assert style.bgcolor.get_truecolor().hex == reference_palette("dark")["focus"]

    asyncio.run(exercise())


def test_runtime_family_heading_shows_only_the_name_on_pointer_entry(
    runtime_family_app: LauncherApp,
) -> None:
    app = runtime_family_app

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await click_runtimes_tab(pilot, app)
            summary = app.query_one("#runtimes .summary").region
            svg = app.export_screenshot()
            _, heading_y = caption_cell(svg, "Radiance", summary)
            heading = Region(summary.x, heading_y, summary.width, 1)

            assert visible_evidence(svg, heading) == "Radiance"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_runtime_families_show_inventory_hierarchy_after_the_tab_is_clicked(
    runtime_family_app: LauncherApp, size: tuple[int, int]
) -> None:
    app = runtime_family_app

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await click_runtimes_tab(pilot, app)
            tab = app.tabs.get_tab(Workspace.RUNTIMES)
            svg = app.export_screenshot()
            for action in ("View runtime", "Versions", "More"):
                caption_cell(svg, action, app.bar.region)
            if size[0] >= 120:
                caption_cell(svg, "Filter", app.bar.region)
            family_rows = [
                caption_cell(svg, family, app.table.region)[1]
                for family in ("Radiance", "Strata", "TabbyAPI")
            ]
            assert family_rows == sorted(set(family_rows))

            workspace = Region(0, tab.region.bottom, size[0], app.bar.region.y - tab.region.bottom)
            badge_x, heading_y = caption_cell(svg, "3 families", workspace)
            title_x, _ = caption_cell(svg, "Runtimes", Region(0, heading_y, size[0], 1))
            assert title_x < badge_x
            inventory = app.query_one("#runtimes .inventory").region
            summary = app.query_one("#runtimes .summary").region
            _, list_y = caption_cell(svg, "Runtime families", inventory)
            _, selection_y = caption_cell(svg, "Radiance", summary)
            assert heading_y < list_y < family_rows[0]
            if size[0] == 80:
                assert inventory.x == summary.x
                assert inventory.bottom < summary.y
            else:
                assert list_y == selection_y
                assert summary.x - inventory.right == 3
            assert summary.bottom <= app.bar.region.y

    asyncio.run(exercise())


def test_runtime_families_keep_selection_and_compact_rows_when_terminal_is_short(
    runtime_family_app: LauncherApp,
) -> None:
    app = runtime_family_app

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await click_runtimes_tab(pilot, app)
            await focus_control(pilot, app.table)
            await pilot.press("down")
            await wait_until(
                pilot,
                lambda: app.table.selected is not None and app.table.selected.label == "strata",
                "Strata row selected",
            )
            target = app.table.target

            for size, stride in (((120, 29), 1), ((160, 24), 1), ((160, 45), 2)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                assert app.table.target == target
                assert app.focused is app.table
                svg = app.export_screenshot()
                first = caption_cell(svg, "Radiance", app.table.region)[1]
                next_row = caption_cell(svg, "Strata", app.table.region)[1]
                assert next_row - first == stride

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_runtime_family_details_show_real_counts_when_selection_changes(
    runtime_family_app: LauncherApp, size: tuple[int, int]
) -> None:
    app = runtime_family_app

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await click_runtimes_tab(pilot, app)
            summary = app.query_one("#runtimes .summary").region
            caption_cell(app.export_screenshot(), "Radiance", summary)
            await focus_control(pilot, app.table)
            await pilot.press("down")
            await wait_until(
                pilot,
                lambda: app.table.selected is not None and app.table.selected.label == "strata",
                "Strata row selected",
            )
            svg = app.export_screenshot()
            _, title_y = caption_cell(svg, "Strata", summary)
            detail = visible_evidence(svg, summary)
            assert detail.count("Strata") == 1
            assert "Radiance" not in detail

            facts = (
                ("Releases", "1 packaged"),
                ("Images", "None recorded"),
                ("Used by", "No profiles"),
            )
            fact_rows = []
            for label, value in facts:
                label_x, fact_y = caption_cell(svg, label, summary)
                value_x, value_y = caption_cell(svg, value, summary)
                assert value_x > label_x
                assert value_y == fact_y
                fact_rows.append(fact_y)
            assert fact_rows[0] == title_y + 2
            stride = 1 if size[0] == 80 else 2
            assert fact_rows == list(range(fact_rows[0], fact_rows[0] + 3 * stride, stride))

    asyncio.run(exercise())


def test_runtime_family_refresh_hides_previous_facts_and_release_identifiers() -> None:
    reading = Event()
    finish = Event()
    release_id = "release-record-814"

    class RuntimeCatalog(Catalog):
        def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
            if scope == Workspace.RUNTIMES and reading.is_set():
                assert finish.wait(timeout=5), "runtime refresh was not released"
            return super().observe(scope, subject)

    catalog = RuntimeCatalog()
    catalog.rows = (
        Row(
            "family",
            "1",
            "radiance",
            "Built",
            "0 available / 1 registered / 2 built",
            (
                ("available", 0),
                ("releases", 1),
                ("installations", 2),
                ("profiles", 1),
                (release_id, "v2.10.1 / Built"),
            ),
        ),
    )
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: not app.first_read, "library inventory")
            assert await pilot.click(app.tabs.get_tab(Workspace.RUNTIMES))
            await wait_until(pilot, lambda: "2 recorded" in rendered(app), "recorded images")
            reading.set()
            try:
                await pilot.press("r")
                await wait_until(pilot, lambda: app.table.loading, "manual refresh")

                screen = rendered(app)
                assert "Refreshing inventory" in screen
                assert "2 recorded" not in screen
                assert release_id not in screen
            finally:
                finish.set()
            await wait_until(pilot, lambda: not app.table.loading, "manual refresh completion")

    asyncio.run(exercise())
