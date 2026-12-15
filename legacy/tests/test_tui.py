"""Headless dashboard and process-lifecycle tests."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import launcher
import pi_config
import pytest
import tui
from docker_endpoint import DockerEngine
from jobs_tui import JobsView
from launcher import LaunchOptions, Recipe
from preparation_tui import PreparationScreen
from readiness import HostChecks, ReadinessReport
from removal_tui import RemovalScreen
from serving_start import ServingContainer
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    Link,
    OptionList,
    RichLog,
    Select,
    Static,
    Switch,
    TabbedContent,
)

RECIPE = Recipe(
    name="alpha",
    directory=Path("/r/alpha/001-2026-11-14-baseline"),
    runtime="strata",
    runtime_directory=Path("/r"),
    adapter="tabbyapi",
    engine="Strata",
    image="image:tag",
    port=5000,
    context=8192,
    draft="on",
    vision="off",
)

OTHER_RECIPE = Recipe(
    name="beta",
    directory=Path("/r/beta/001-2026-11-14-baseline"),
    runtime="tabbyapi",
    runtime_directory=Path("/r"),
    adapter="tabbyapi",
    engine="TabbyAPI",
    image="image:tag",
    port=5001,
    context=8192,
    draft="off",
    vision="off",
)

INSTANCE_RECORD = {
    "instance": "strata-alpha",
    "recipe": "alpha",
    "status": "running",
    "ports": "5005->5000/tcp",
}


class SilentApp(tui.LlmRecipesApp):
    """Skips the automatic background refresh so tests stay deterministic."""

    def refresh_all(self) -> None:
        pass


def make_app() -> SilentApp:
    return SilentApp()


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_catalog_save_preserves_checked_recipe_hidden_by_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    from recipe_library import CatalogEntry, LibraryObservation, read_membership
    from textual.widgets import SelectionList

    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    monkeypatch.setattr(
        "recipe_library_tui.observe_catalog",
        lambda *_: LibraryObservation(
            None, {"alpha": CatalogEntry(RECIPE), "beta": CatalogEntry(OTHER_RECIPE)}
        ),
    )

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=size) as pilot:
            assert await pilot.click("#recipe-library")
            async with asyncio.timeout(5):
                while app.screen.query_one("#catalog-save", Button).disabled:
                    await pilot.pause()
            assert read_membership(tmp_path) is None
            choices = app.screen.query_one(SelectionList)
            choices.focus()
            await pilot.press("space")
            assert await pilot.click("#catalog-search")
            await pilot.press("b", "e", "t", "a")
            assert choices.option_count == 1

            assert await pilot.click("#catalog-save")

            assert read_membership(tmp_path) == ("alpha",)

    asyncio.run(scenario())


def test_library_refresh_checks_only_available_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from recipe_library import CatalogEntry, LibraryObservation

    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    monkeypatch.setattr(
        tui,
        "observe_library",
        lambda *_: LibraryObservation(
            ("alpha", "missing"),
            {"alpha": CatalogEntry(RECIPE), "missing": CatalogEntry(None, reason="Not installed")},
        ),
    )
    monkeypatch.setattr(tui, "inspect_host", Mock())
    probe = Mock(side_effect=ValueError("Fixture readiness failure"))
    monkeypatch.setattr(tui, "load_readiness", probe)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            app.load_recipes(app._recipe_generation)
            async with asyncio.timeout(5):
                while not probe.called:
                    await pilot.pause()

            probe.assert_called_once()
            assert probe.call_args.args[0] == RECIPE
            rows = app.query_one("#recipe-table", DataTable)
            assert rows.row_count == 2
            assert rows.get_cell("missing", "readiness") == "Unavailable"

    asyncio.run(scenario())


def test_recipe_refresh_retains_selection_when_recipe_order_changes() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test():
            app._fill_recipes({RECIPE.name: RECIPE, OTHER_RECIPE.name: OTHER_RECIPE})
            table = app.query_one("#recipe-table", DataTable)
            table.move_cursor(row=1)

            app._fill_recipes({OTHER_RECIPE.name: OTHER_RECIPE, RECIPE.name: RECIPE})

            assert table.get_row_index(OTHER_RECIPE.name) == table.cursor_row

    asyncio.run(scenario())


def test_refresh_reloads_active_workspace_and_restores_focus_after_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(60, 20)) as pilot:
            table = app.query_one("#recipe-table", DataTable)
            table.focus()
            recipes = Mock()
            monkeypatch.setattr(app, "refresh_all", recipes)
            await pilot.press("r")
            recipes.assert_called_once()

            await pilot.press("j")
            jobs = Mock()
            monkeypatch.setattr(app.query_one(JobsView), "refresh_jobs", jobs)
            await pilot.press("r")
            jobs.assert_called_once()
            await pilot.press("escape")
            assert table.has_focus

    asyncio.run(scenario())


@pytest.mark.parametrize("tab", ["recipes", "instances", "runtimes"])
def test_jobs_shortcut_opens_same_workspace_from_each_tab(tab: str) -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(60, 20)) as pilot:
            dashboard = app.screen
            tabs = app.query_one(TabbedContent)
            tabs.active = tab
            await pilot.pause()

            await pilot.press("j")

            assert app.screen is dashboard
            assert tabs.active == "dashboard-jobs"
            assert app.query_one("#recipe-table", DataTable).row_count == 0
            await pilot.press("escape")
            assert tabs.active == tab

    asyncio.run(scenario())


def test_jobs_shortcut_leaves_runtime_source_input_unchanged_except_typed_key() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            from textual.widgets import Collapsible

            tabs = app.query_one(TabbedContent)
            tabs.active = "runtimes"
            app.query_one("#runtime-source-details", Collapsible).collapsed = False
            field = app.query_one("#runtime-source", Input)
            field.value = ""
            field.focus()
            await pilot.pause()

            await pilot.press("j")

            assert field.value == "j"
            assert tabs.active == "runtimes"

    asyncio.run(scenario())


def test_dashboard_refuses_to_quit_when_the_command_palette_covers_active_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from job_cleanup_tui import JobCleanupScreen
    from textual.app import App

    quit_app = AsyncMock()
    monkeypatch.setattr(App, "action_quit", quit_app)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(60, 20)) as pilot:
            cleanup = JobCleanupScreen(tmp_path, ())
            await app.push_screen(cleanup)
            await app.workers.wait_for_complete()
            cleanup.busy = True
            await pilot.press("ctrl+p")
            assert app.screen is not cleanup
            assert cleanup in app.screen_stack

            await app.action_quit()

            quit_app.assert_not_awaited()
            status = cleanup.query_one("#job-cleanup-status", Static)
            assert "Cleanup is running" in str(status.content)

    asyncio.run(scenario())


def test_instances_explains_listing_failure_instead_of_showing_an_empty_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> list[dict[str, str]]:
        raise RuntimeError("daemon unavailable")

    monkeypatch.setattr(tui, "load_instances", fail)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            app.query_one(TabbedContent).active = "instances"
            app._fill_instances([])
            status = app.query_one("#instance-observation", Static)
            assert "No running instances" in str(status.content)

            app.load_instances()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "daemon unavailable" in str(status.content)
            assert "No running instances" not in str(status.content)

    asyncio.run(scenario())


def test_instance_poll_preserves_a_slow_observation_when_another_tick_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    started, finish = threading.Event(), threading.Event()

    def slow_listing() -> list[dict[str, str]]:
        started.set()
        assert finish.wait(timeout=5)
        return [INSTANCE_RECORD]

    listing = Mock(side_effect=slow_listing)
    monkeypatch.setattr(tui, "load_instances", listing)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test():
            try:
                app._tick()
                assert await asyncio.to_thread(started.wait, 5)
                app._tick()
            finally:
                finish.set()
            await app.workers.wait_for_complete()

            listing.assert_called_once_with()
            assert app.query_one("#instance-table", DataTable).row_count == 1

    asyncio.run(scenario())


def test_recipe_table_lists_name_without_repeating_model_metadata(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "models.lock.json").write_text('{"target": {"directory": "publisher-model-3bpw"}}')
    recipe = replace(RECIPE, directory=tmp_path, runtime="exllamav3-tabbyapi/releases/v1-effective")

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_recipes({"alpha": recipe})
            table = app.query_one("#recipe-table", DataTable)
            assert [str(column.label) for column in table.ordered_columns] == [
                "Readiness",
                "Name",
                "Service",
                "Effective release",
                "Port",
            ]
            assert table.row_count == 1
            assert table.get_row_at(0) == [
                "checking…",
                "alpha",
                "tabbyapi",
                "exllamav3-tabbyapi/releases/v1-effective",
                "5000",
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("model_id", "label"),
    [(None, "publisher/target-gguf · IQ4_XS"), ("target-iq4-xs", "target-iq4-xs")],
)
def test_readiness_keeps_the_observed_strata_model_when_the_lock_changes(
    tmp_path: Path, model_id: str | None, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    lock: dict[str, object] = {
        "repository": "publisher/target-gguf",
        "files": [
            {"path": "vision/mmproj.gguf"},
            {"path": "IQ4_XS/target-00002-of-00003.gguf"},
            {"path": "IQ4_XS/target-00001-of-00003.gguf"},
        ],
    }
    if model_id is not None:
        lock["model_id"] = model_id
    lock_path = config / "models.lock.json"
    lock_path.write_text(json.dumps(lock))
    recipe = replace(RECIPE, directory=tmp_path, adapter="strata")

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            app._fill_recipes({recipe.name: recipe})
            observation = ReadinessReport(
                recipe.name,
                "/models",
                recipe.runtime,
                recipe.image,
                recipe.context,
                recipe.draft,
                recipe.vision,
                "2026-01-01",
                "2026-01-01",
                (),
            )
            monkeypatch.setattr(tui, "load_readiness", lambda *_: observation)
            worker = app._check_readiness(recipe, Mock(spec=HostChecks), app._recipe_generation)
            await asyncio.wait_for(worker.wait(), timeout=5)
            lock_path.write_text('{"model_id": "replacement-model"}')

            await pilot.press("d")

            details = app.screen.query_one("#readiness-details", Static)
            assert f"Model: {label}" in str(details.render())

    asyncio.run(scenario())


def test_fill_recipes_replaces_rows_and_keeps_cursor_within_bounds() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_recipes({"alpha": RECIPE})
            table = app.query_one("#recipe-table", DataTable)
            table.move_cursor(row=0)
            app._fill_recipes({"beta": OTHER_RECIPE})
            assert table.row_count == 1
            assert table.ordered_rows[0].key == "beta"
            assert table.cursor_row == 0

    asyncio.run(scenario())


def test_selected_recipe_name_reports_cursor_row_or_none() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app._selected_name("#recipe-table") is None
            app._fill_recipes({"alpha": RECIPE})
            app.query_one("#recipe-table", DataTable).move_cursor(row=0)
            assert app._selected_name("#recipe-table") == "alpha"

    asyncio.run(scenario())


def test_fill_instances_renders_status_and_ports() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_instances([INSTANCE_RECORD])
            table = app.query_one("#instance-table", DataTable)
            assert table.row_count == 1
            row = table.get_row_at(0)
            assert row[0] == "strata-alpha"
            assert row[2] == "running"
            assert row[3] == "5005->5000/tcp"

    asyncio.run(scenario())


def test_stop_selected_without_focused_row_does_not_run_any_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def execute(command: list[str]) -> int:
        calls.append(command)
        return 0

    monkeypatch.setattr(tui, "execute", execute)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_instances([])
            app.action_stop_selected()
            await pilot.pause()
            assert calls == []

    asyncio.run(scenario())


def test_start_selected_without_focused_row_does_not_run_any_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def execute(command: list[str]) -> int:
        calls.append(command)
        return 0

    monkeypatch.setattr(tui, "execute", execute)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_recipes({})
            app.action_start_selected()
            await pilot.pause()
            assert calls == []

    asyncio.run(scenario())


def test_prepare_key_opens_selected_recipe_only_on_recipes_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preview = Mock(side_effect=ValueError("Fixture preview failure"))
    monkeypatch.setattr("preparation_tui.plan_recipe_preparation", preview)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            app._fill_recipes({})
            await pilot.press("p")
            assert not isinstance(app.screen, PreparationScreen)

            app._fill_recipes({RECIPE.name: RECIPE})
            tabs = app.query_one(TabbedContent)
            tabs.active = "instances"
            await pilot.pause()
            await pilot.press("p")
            assert not isinstance(app.screen, PreparationScreen)

            tabs.active = "recipes"
            await pilot.pause()
            await pilot.press("p")
            screen = app.screen
            assert isinstance(screen, PreparationScreen)
            assert screen.recipe == RECIPE
            assert screen.query_one("#prep-confirm", Button).disabled
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            preview.assert_called_once()

    asyncio.run(scenario())


def test_configure_launch_uses_recipe_defaults_independently_of_prepare(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recipe = replace(RECIPE, runtime="exllamav3-tabbyapi/releases/example")
    models = tmp_path / "models"
    models.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(models, target_is_directory=True)
    monkeypatch.setattr(tui, "DEFAULT_MODELS", alias)
    monkeypatch.setattr(
        "preparation_tui.plan_recipe_preparation", Mock(side_effect=ValueError("Fixture preview"))
    )
    monkeypatch.setattr(tui, "load_instances", list)
    launched: list[LaunchOptions] = []
    monkeypatch.setattr(tui, "launch_recipe", lambda recipe, options: launched.append(options))

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            app._fill_recipes({recipe.name: recipe})
            await pilot.press("s")
            launch = app.screen
            assert not launch.query("#launch-prepare")
            launch.query_one("#launch-draft", Switch).value = False
            launch.query_one("#launch-vision", Select).value = "on"
            await pilot.press("escape", "p")
            prepare = app.screen
            assert isinstance(prepare, PreparationScreen)
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert prepare.query_one("#prep-draft", Switch).value is True
            assert prepare.query_one("#prep-vision", Select).value == "off"
            prepare.query_one("#prep-draft", Switch).value = False
            prepare.query_one("#prep-vision", Select).value = "on"
            prepare.query_one("#prep-root", Input).value = str(tmp_path / "other")

            await pilot.press("escape", "s")
            launch = app.screen
            assert launch.query_one("#launch-draft", Switch).value is True
            assert launch.query_one("#launch-vision", Select).value == "off"
            preview = str(launch.query_one("#launch-preview", Static).content)
            assert f"Data root: {models}" in preview
            assert f"Release: {recipe.runtime}" in preview
            assert not launched
            await pilot.click("#launch-start")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)

    asyncio.run(scenario())
    assert [(options.models, options.draft, options.vision) for options in launched] == [
        (models, "on", "off")
    ]


@pytest.mark.parametrize(("key", "prefix"), [("p", "prep"), ("s", "launch")])
def test_recipe_form_hides_unsupported_controls_for_radiance(
    key: str, prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "preparation_tui.plan_recipe_preparation", Mock(side_effect=ValueError("Fixture preview"))
    )
    recipe = replace(RECIPE, adapter="radiance", engine="radiance", draft="off")

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            app._fill_recipes({recipe.name: recipe})
            await pilot.press(key)

            assert app.screen.query(f"#{prefix}-{'root' if key == 'p' else 'context'}")
            assert not app.screen.query(f"#{prefix}-draft")
            assert not app.screen.query(f"#{prefix}-vision")
            assert not app.screen.query(f"#{prefix}-api-monitor")

    asyncio.run(scenario())


def test_removal_keys_open_the_matching_preview_flow() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_recipes({RECIPE.name: RECIPE})
            app.query_one("#recipe-table", DataTable).move_cursor(row=0)

            await pilot.press("R")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, RemovalScreen)
            assert screen.recipe is RECIPE
            assert screen.clean is False
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("c")
            await pilot.pause()
            assert isinstance(app.screen, RemovalScreen)
            assert app.screen.clean is True

    asyncio.run(scenario())


def test_removal_keys_ignore_missing_rows_and_the_instances_tab() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._fill_recipes({})
            await pilot.press("R")
            await pilot.press("c")
            await pilot.pause()
            assert not isinstance(app.screen, RemovalScreen)

            app._fill_recipes({RECIPE.name: RECIPE})
            app.query_one(TabbedContent).active = "instances"
            await pilot.pause()
            await pilot.press("R")
            await pilot.pause()
            assert not isinstance(app.screen, RemovalScreen)

    asyncio.run(scenario())


def test_main_authenticates_before_opening_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    authenticated = False

    def authenticate() -> None:
        nonlocal authenticated
        authenticated = True

    def run(app: tui.LlmRecipesApp) -> None:
        assert authenticated

    monkeypatch.setattr(tui, "refresh_sudo_ticket", authenticate, raising=False)
    monkeypatch.setattr(tui.LlmRecipesApp, "run", run)
    assert tui.main() == 0


def test_start_records_facts_after_container_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = "a" * 64
    monkeypatch.setattr(tui, "load_recipes", lambda: {RECIPE.name: RECIPE})
    engine = DockerEngine("unix:///fixture.sock", interactive=False)
    monkeypatch.setattr(DockerEngine, "current", lambda **kwargs: engine)
    monkeypatch.setattr(
        launcher, "create_serving_container", lambda *args: ServingContainer(identity, engine)
    )
    recorded: list[str] = []
    syncs = []
    monkeypatch.setattr(pi_config, "sync_recipe", lambda *args: syncs.append(args))
    monkeypatch.setattr(tui, "require_ready", lambda *args: None)
    monkeypatch.setattr(tui, "gpu_groups", list)
    monkeypatch.setattr(tui, "prepare_start", lambda *args: None)
    monkeypatch.setattr(
        launcher,
        "record_start_facts",
        lambda recipe, options, **kwargs: recorded.append(kwargs["container_id"]),
    )
    monkeypatch.setattr(
        launcher,
        "_capture_quiet",
        lambda command: subprocess.CompletedProcess(command, 0, "true sha256:accepted", ""),
    )

    def execute(command: list[str]) -> int:
        assert not recorded
        assert command[-3:] == ["container", "start", identity]
        return 0

    monkeypatch.setattr(tui, "execute", execute)
    monkeypatch.setattr(tui, "load_instances", list)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app._recipes = {"alpha": RECIPE}
            app._fill_recipes(app._recipes)
            app.action_start_selected()
            await pilot.pause()
            await pilot.press("enter")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
            await pilot.pause()
            assert recorded == [identity]
            assert syncs == [
                (
                    RECIPE.directory / "config/pi.models.json",
                    RECIPE.port,
                    RECIPE.context,
                    RECIPE.vision,
                )
            ]
            assert "Started alpha" in str(app.query_one("#status", Static).render())

    asyncio.run(scenario())


@pytest.mark.parametrize("close_app", [False, True])
def test_logs_reaps_quiet_process_when_closed(
    monkeypatch: pytest.MonkeyPatch, close_app: bool
) -> None:
    import sys

    async def scenario() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            "import time; print('ready'); time.sleep(60)",
            stdout=asyncio.subprocess.PIPE,
        )
        started = asyncio.Event()

        async def start(instance: str) -> asyncio.subprocess.Process:
            started.set()
            return process

        monkeypatch.setattr(tui, "start_log_process", start)
        app = make_app()
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                app.push_screen(tui.LogStreamScreen("alpha"))
                await asyncio.wait_for(started.wait(), timeout=5)
                if not close_app:
                    await pilot.press("escape")
                    await asyncio.wait_for(process.wait(), timeout=5)
            await asyncio.wait_for(process.wait(), timeout=5)
            assert process.returncode is not None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(scenario())


def test_closing_logs_keeps_a_queued_instance_observation_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    async def start(_instance: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", stdout=asyncio.subprocess.PIPE
        )

    monkeypatch.setattr(tui, "start_log_process", start)
    monkeypatch.setattr(tui, "load_instances", lambda: [INSTANCE_RECORD])

    async def scenario() -> None:
        finish = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            asyncio.get_running_loop().set_default_executor(executor)
            executor.submit(finish.wait, 5)
            app = make_app()
            async with app.run_test() as pilot:
                try:
                    screen = tui.LogStreamScreen("alpha")
                    await app.push_screen(screen)
                    app.load_instances()
                    await pilot.pause()
                    await pilot.press("escape")
                    await pilot.pause()
                    assert app.screen is not screen
                finally:
                    finish.set()

                await app.workers.wait_for_complete()
                assert app.query_one("#instance-table", DataTable).row_count == 1

    asyncio.run(scenario())


def test_log_view_explains_when_a_quiet_stream_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    async def start(_instance: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", "raise SystemExit(7)", stdout=asyncio.subprocess.PIPE
        )

    monkeypatch.setattr(tui, "start_log_process", start)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            screen = tui.LogStreamScreen("alpha")
            await app.push_screen(screen)
            await app.workers.wait_for_complete()
            await pilot.pause()

            status = str(screen.query_one("#log-status", Static).content)
            assert "alpha" in status
            assert "exit code 7" in status

    asyncio.run(scenario())


def test_log_view_keeps_scroll_position_when_new_lines_arrive_while_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    async def scenario() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            "import sys; print('\\n'.join(str(n) for n in range(100))); "
            "[print(line.strip()) for line in sys.stdin]",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None

        async def start(_instance: str) -> asyncio.subprocess.Process:
            return process

        monkeypatch.setattr(tui, "start_log_process", start)
        try:
            async with make_app().run_test(size=(60, 20)) as pilot:
                app = pilot.app
                screen = tui.LogStreamScreen("alpha")
                await app.push_screen(screen)
                log = screen.query_one(RichLog)
                follow = screen.query_one("#log-follow", Button)
                follow.active_effect_duration = 0
                async with asyncio.timeout(5):
                    while len(log.lines) < 100:
                        await pilot.pause()
                assert await pilot.click("#log-follow")
                log.scroll_home(animate=False)
                await pilot.pause()
                position = log.scroll_y

                process.stdin.write(b"new line\n")
                await process.stdin.drain()
                async with asyncio.timeout(5):
                    while len(log.lines) < 101:
                        await pilot.pause()

                assert log.scroll_y == position
                assert await pilot.click("#log-follow")
                await pilot.pause()
                assert log.scroll_y > position
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(scenario())


def test_load_instances_reports_docker_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr(
        "tui.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 1, "", "daemon unavailable"),
    )
    with pytest.raises(RuntimeError, match="daemon unavailable"):
        tui.load_instances()


def test_execute_avoids_interactive_sudo_and_reports_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["sudo", "-n", "docker", "stop", "example"]
        assert kwargs["capture_output"] is True
        return subprocess.CompletedProcess(command, 1, "", "credentials expired")

    monkeypatch.setattr("tui.subprocess.run", run)
    with pytest.raises(RuntimeError, match="credentials expired"):
        tui.execute(["sudo", "docker", "stop", "example"])


@pytest.mark.parametrize(("adapter", "vision"), [("strata", "cpu"), ("tabbyapi", "on")])
def test_launch_form_reuses_validated_options_and_retains_edits_after_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter: str, vision: str
) -> None:
    launched: list[LaunchOptions] = []
    recipe = replace(RECIPE, adapter=adapter)

    def launch(selected: Recipe, options: LaunchOptions) -> str | None:
        assert selected == recipe
        launched.append(options)
        if len(launched) == 1:
            raise RuntimeError("port is already allocated")
        return None

    monkeypatch.setattr(tui, "DEFAULT_MODELS", tmp_path)
    monkeypatch.setattr(tui, "launch_recipe", launch)
    monkeypatch.setattr(
        tui,
        "load_instances",
        lambda: [
            INSTANCE_RECORD,
            {**INSTANCE_RECORD, "instance": "coding"},
        ],
    )

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            app._recipes = {recipe.name: recipe}
            app._fill_recipes(app._recipes)
            await pilot.press("s")
            form = app.screen
            form.query_one("#launch-start", Button).active_effect_duration = 0
            assert form.query_one("#launch-context", Input).value == str(recipe.context)
            form.query_one("#launch-name", Input).value = "coding"
            form.query_one("#launch-context", Input).value = "12345"
            await pilot.click("#launch-start")
            assert not launched
            assert "multiple of 256" in str(form.query_one("#launch-error", Static).render())

            context = form.query_one("#launch-context", Input)
            context.focus()
            await pilot.press("down", "end", "enter")
            assert context.value == "262144"
            assert context.has_focus
            await pilot.press("ctrl+shift+a", "6", "5", "7", "9", "2")
            assert context.value == "65792"
            await pilot.press("enter", "escape")
            assert app.screen is form
            assert context.value == "65792"
            await pilot.click("#context-arrow")
            menu = form.query_one("#context-presets", OptionList)
            assert menu.display
            await pilot.click("#context-arrow")
            assert not menu.display
            await pilot.click("#context-arrow")
            await pilot.press("home", "down", "enter")
            assert context.value == "65536"
            form.query_one("#launch-port", Input).value = "8081"
            form.query_one("#launch-draft", Switch).value = False
            assert bool(form.query("#launch-api-monitor")) == (adapter == "strata")
            if adapter == "strata":
                monitor = form.query_one("#launch-api-monitor", Checkbox)
                assert not monitor.value
                monitor.value = True
            form.query_one("#launch-vision", Select).value = vision
            await pilot.pause()
            assert "127.0.0.1:8081/v1" in str(form.query_one("#launch-preview", Static).render())

            await pilot.click("#launch-start")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
            assert app.screen is form
            assert form.query_one("#launch-port", Input).value == "8081"
            assert "port is already allocated" in str(
                form.query_one("#launch-error", Static).render()
            )

            await pilot.click("#launch-start")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
            await pilot.pause()
            assert app.screen is not form
            assert app.query_one(TabbedContent).active == "instances"
            assert app._selected_name("#instance-table") == "coding"
            assert "127.0.0.1:8081/v1" in str(app.query_one("#status", Static).render())

    asyncio.run(scenario())
    assert (
        launched
        == [
            LaunchOptions(
                "coding",
                tmp_path,
                tmp_path / "logs/coding",
                65536,
                "off",
                vision,
                8081,
                True,
                api_monitor=adapter == "strata",
            )
        ]
        * 2
    )


def test_launch_form_resets_defaults_and_escape_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: list[LaunchOptions] = []
    monkeypatch.setattr(tui, "launch_recipe", lambda recipe, options: launched.append(options))

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            app._recipes = {RECIPE.name: RECIPE}
            app._fill_recipes(app._recipes)
            await pilot.press("s")
            form = app.screen
            form.query_one("#launch-name", Input).value = "custom"
            form.query_one("#launch-port", Input).value = "8081"
            form.query_one("#launch-context", Input).value = "196608"
            await pilot.click("#launch-reset")
            assert form.query_one("#launch-context", Input).value == str(RECIPE.context)
            assert form.query_one("#launch-name", Input).value == RECIPE.name
            assert form.query_one("#launch-port", Input).value == str(RECIPE.port)
            await pilot.press("escape")
            assert app.screen is not form

    asyncio.run(scenario())
    assert not launched


def test_instance_dashboard_links_follow_selected_published_port() -> None:
    async def scenario() -> None:
        app = make_app()
        async with app.run_test() as pilot:
            strata = replace(OTHER_RECIPE, adapter="strata", port=8080)
            app._fill_recipes({RECIPE.name: RECIPE, strata.name: strata})
            records = [
                {**INSTANCE_RECORD, "instance": "one", "ports": "127.0.0.1:8081->5000/tcp"},
                {
                    **INSTANCE_RECORD,
                    "instance": "two",
                    "recipe": strata.name,
                    "ports": "127.0.0.1:8082->8080/tcp",
                },
            ]
            app.query_one(TabbedContent).active = "instances"
            app._fill_instances(records)
            await pilot.pause()
            link = app.query_one("#instance-dashboard", Link)
            assert link.display
            assert link.url == "http://127.0.0.1:8081/ui/status"
            app.query_one("#instance-table", DataTable).move_cursor(row=1)
            await pilot.pause()
            assert link.url == "http://127.0.0.1:8082/"
            app._fill_instances([])
            await pilot.pause()
            assert not link.display

    asyncio.run(scenario())


def test_launch_form_shows_effective_selection_and_starts_without_llm_controls_for_comfyui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recipe = launcher.discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    launched: list[LaunchOptions] = []
    monkeypatch.setattr(tui, "DEFAULT_MODELS", tmp_path)
    monkeypatch.setattr(tui, "launch_recipe", lambda recipe, options: launched.append(options))
    monkeypatch.setattr(tui, "load_instances", list)

    async def scenario() -> None:
        app = make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            app._recipes = {recipe.name: recipe}
            app._fill_recipes(app._recipes)
            await pilot.press("s")
            form = app.screen
            for control in ("context", "draft", "vision", "api-monitor", "prepare"):
                assert not form.query(f"#launch-{control}")
            port = form.query_one("#launch-port", Input)
            port.value = "8288"
            await pilot.click("#launch-reset")
            assert port.value == "8188"
            port.value = "8288"
            await pilot.pause()
            preview = str(form.query_one("#launch-preview", Static).content)
            assert "ComfyUI: http://127.0.0.1:8288/" in preview
            assert f"Release: {recipe.runtime}" in preview
            assert f"Data root: {tmp_path}" in preview

            await pilot.click("#launch-start")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
            await pilot.pause()

            assert "ComfyUI: http://127.0.0.1:8288/" in str(
                app.query_one("#status", Static).render()
            )

    asyncio.run(scenario())
    assert [options.port for options in launched] == [8288]
