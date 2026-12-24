import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Snapshot, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.benchmark import Benchmark
from tests.instances.external import External
from tests.tui.instances.services import FIRST, SECOND, service
from tests.tui.instances.test_endpoints import Endpoints
from tests.tui.instances.test_lifecycle import Live
from tests.tui.instances.test_managed import launch_then_edit_profile
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_details_restores_exact_launch_when_logs_close(
    size: tuple[int, int], pointer: bool
) -> None:
    async def run() -> None:
        services = Live()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            if pointer:
                assert await pilot.click("#shell-instance_details")
            else:
                await pilot.press("i")
            assert app.screen.id == "instance"
            screen = check_bar(app)
            assert "model-id" in screen
            assert "coding r7" in screen
            assert "Settings at launch" in screen
            assert "Logs" in screen
            assert not services.readers
            assert app.focused is app.screen.query_one("#instance-logs")

            if pointer:
                assert await pilot.click("#instance-logs")
            else:
                await pilot.press("l")
            assert app.screen.id == "logs"
            assert services.readers[-1][0] == FIRST
            await pilot.press("escape")
            assert app.screen.id == "instance"
            assert "coding r7" in rendered(app)
            if pointer:
                assert app.focused is app.screen.query_one("#instance-logs")
            await pilot.press("escape")
            assert app.table.selected == services.rows[0]
            if pointer:
                assert app.focused is app.query_one("#shell-instance_details")
                app.table.focus()
            else:
                assert app.focused is app.table
            await pilot.press("enter")
            assert app.screen.id == "logs"

    asyncio.run(run())


def test_details_refuses_replacement_when_returning_from_logs() -> None:
    async def run() -> None:
        services = Live()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("i", "l")
            assert app.screen.id == "logs"

            services.rows = (service(SECOND),)
            await pilot.press("escape", "s", "l", "c", "k", "h")

            assert app.screen.id == "instance"
            assert "unavailable or replaced" in rendered(app)
            assert not services.connections
            assert all(key == FIRST for key, _ in services.readers)

    asyncio.run(run())


def test_instances_explains_blocked_actions_when_busy() -> None:
    async def run() -> None:
        services = Live()
        row = services.rows[0]
        services.rows = (
            replace(row, details=(*row.details, ("busy", True)), actions=("logs", "connect")),
        )
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            assert "Busy" in rendered(app)
            await pilot.press("i", "s", "h", "k")
            assert app.screen.id == "instance"
            assert "Busy" in rendered(app)

    asyncio.run(run())


def test_instances_keeps_management_without_service_actions_when_empty() -> None:
    async def run() -> None:
        services = Endpoints()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            screen = check_bar(app)
            assert "Manage endpoints" in screen
            assert "Logs" not in screen
            assert "reserved port" in screen
            assert app.bar.query_one("#shell-endpoints").has_class("-recommended")
            await pilot.press("e")
            assert app.screen.id == "endpoints"

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_details_borrows_same_instance_from_more_and_shortcut_after_profile_edit(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, instance, _ = launch_then_edit_profile(tmp_path, External())
    before = backend.jobs.recent()
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        instances=backend.instances(),
        performance=backend.performance(),
    )

    async def run() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("i")
            screen = check_bar(app)
            assert "Verify inference" in screen
            assert "local-api" in screen
            assert "new-id" not in screen
            assert "8192" in screen
            await pilot.press("k")
            shortcut = app.screen
            assert isinstance(shortcut, Benchmark)
            assert shortcut.row.key == instance.key
            await pilot.press("escape", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index("instance.benchmark")
            assert await pilot.click(menu, offset=(2, index - int(menu.scroll_y)))
            selected = app.screen
            assert isinstance(selected, Benchmark)
            assert selected.row == shortcut.row
            await pilot.press("escape", "h")
            assert app.screen.id == "review"
            await pilot.press("escape")
            assert app.screen.id == "instance"
            assert backend.jobs.recent() == before

    asyncio.run(run())


def test_details_keeps_new_focus_when_return_observation_is_delayed() -> None:
    waiting, release = Event(), Event()

    class Delayed(Live):
        def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
            if waiting.is_set():
                assert release.wait(5)
            return super().observe(scope, subject)

    async def run() -> None:
        services = Delayed()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("i")
            assert await pilot.click("#instance-logs")
            waiting.set()
            try:
                await pilot.press("escape", "tab")
                focus = app.focused
                assert "ready" not in rendered(app).lower()
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "ready" in rendered(app).lower()
            assert app.focused is focus

    asyncio.run(run())


def test_details_shows_precision_and_image_when_drafting_is_enabled() -> None:
    async def run() -> None:
        services = Live()
        row = services.rows[0]
        extra = (("cache_bits", 6), ("draft", True), ("draft_bits", 4), ("compat_bf16", False))
        services.rows = (replace(row, details=(*row.details, *extra)),)
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(160, 45)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("i")
            screen = rendered(app)
            for value in (
                "Cache: 6 bits",
                "Draft: 4 bits",
                "BF16 compatibility: Off",
            ):
                assert value in screen
            await pilot.press("i")
            assert "image-digest" in rendered(app)
            await pilot.press("i")
            assert "Cache: 6 bits" in rendered(app)

    asyncio.run(run())


def test_endpoints_distinguishes_active_port_when_no_client_is_bound(tmp_path: Path) -> None:
    backend, _, _ = launch_then_edit_profile(tmp_path, External())
    app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))

    async def run() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e")
            screen = check_bar(app)
            assert "Active" in screen
            assert "No managed client" in screen
            assert "Reservations survive Stop" not in screen

    asyncio.run(run())
