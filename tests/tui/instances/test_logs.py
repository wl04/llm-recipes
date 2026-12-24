import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import RichLog

from llm_recipes.application.contracts import InstanceKey, Row, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import edges
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.tui.instances.services import FIRST, SECOND, Services, service
from tests.tui.instances.test_managed import activate, interface
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_logs_restore_exact_instance_after_back_when_inventory_reorders(
    size: tuple[int, int], pointer: bool
) -> None:
    async def run() -> None:
        services = Services()
        app = LauncherApp(services, instances=services)
        async with app.run_test(size=size) as pilot:
            if pointer:
                await pilot.click(app.tabs.get_tab("instances"))
                await pilot.click("#instances-table", offset=(3, 2))
                if len(app.screen_stack) == 1:
                    await pilot.click("#shell-logs")
            else:
                await select_workspace(pilot, app, Workspace.INSTANCES)
                await pilot.press("down", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "logs"
            assert services.readers
            assert all(key == SECOND for key, _ in services.readers)
            screen = rendered(app)
            assert "Logs  ·  last 200 lines" in screen
            assert "Back closes the reader only" in screen
            assert "Following" in screen
            assert app.focused is app.screen.query_one("#logs-back")
            assert "Loading [bold]" in screen
            assert "[31m" not in screen
            assert "\u202e" not in screen
            assert "coding" in rendered(app)
            assert "8112" in rendered(app)
            assert "loading" in rendered(app)
            check_bar(app)
            services.rows = tuple(reversed(services.rows))
            before = services.readers.copy()
            if pointer:
                await pilot.click("#logs-back")
            else:
                await pilot.press("escape")
            await app.workers.wait_for_complete()
            app.poll()
            await app.workers.wait_for_complete()

            assert len(app.screen_stack) == 1
            assert app.table.selected == services.rows[0]
            assert services.readers == before
            assert app.focused is app.table or app.focused is app.query_one("#shell-logs")
            assert ("instances", "shell.logs", "logs") in edges()
            assert ("logs", "logs.back", "instances") in edges()

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_logs_show_start_of_bounded_tail_when_records_wrap(
    size: tuple[int, int], pointer: bool
) -> None:
    async def run() -> None:
        services = Services()
        services.history = (
            "excluded record",
            "first retained record " + "x" * 2048,
            *(f"event {index:03}" for index in range(198)),
            "latest record",
        )
        app = LauncherApp(services, instances=services)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await activate(pilot, pointer, "#shell-logs", "enter")
            await app.workers.wait_for_complete()
            await wait_until(pilot, lambda: "latest record" in rendered(app), "end of log tail")
            await pilot.press("p")

            log = app.screen.query_one(RichLog)
            if pointer:
                scrollbar = log.vertical_scrollbar
                assert await pilot.mouse_down(scrollbar, offset=(0, scrollbar.size.height - 1))
                above_scrollbar = (scrollbar.region.x, scrollbar.region.y - 1)
                await pilot.hover(offset=above_scrollbar)
                await pilot.mouse_up(offset=above_scrollbar)
            else:
                await pilot.press("shift+tab")
                assert app.focused is log
                await pilot.press("home")

            await wait_until(pilot, lambda: log.scroll_y == 0, "start of log tail")
            screen = rendered(app)
            assert "first retained record" in screen
            assert "excluded record" not in screen
            assert services.readers[-1] == (FIRST, 200)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_logs_focus_counterpart_when_activating_toggle(
    size: tuple[int, int], pointer: bool
) -> None:
    async def run() -> None:
        services = Services()
        app = LauncherApp(services, instances=services)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await activate(pilot, pointer, "#shell-logs", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            if not pointer:
                await pilot.press("tab")
                assert app.focused is app.screen.query_one("#logs-pause")
            await activate(pilot, pointer, "#logs-pause", "enter")

            assert "Paused" in rendered(app)
            assert app.focused is app.screen.query_one("#logs-follow")

            if pointer:
                assert await pilot.click("#logs-follow", offset=(1, 0))
            else:
                await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Following" in rendered(app)
            assert app.focused is app.screen.query_one("#logs-pause")

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("reader", [False, True])
def test_logs_preserve_other_focus_when_using_toggle_shortcuts(
    size: tuple[int, int], reader: bool
) -> None:
    async def run() -> None:
        services = Services()
        app = LauncherApp(services, instances=services)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await activate(pilot, False, "", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            control = (
                app.screen.query_one(RichLog) if reader else app.screen.query_one("#logs-back")
            )
            if reader:
                assert await pilot.click(control)
            assert app.focused is control

            await pilot.press("p")

            assert "Paused" in rendered(app)
            assert app.focused is control

            await pilot.press("f")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Following" in rendered(app)
            assert app.focused is control

    asyncio.run(run())


def test_logs_suspend_reads_when_paused_or_covered() -> None:
    async def run() -> None:
        services = Services()
        services.history = ("latest",)
        app = LauncherApp(services, instances=services)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.click("#shell-logs")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "latest" in rendered(app)
            await pilot.press("p")
            services.history = ("after pause",)
            before = services.readers.copy()
            app.poll()
            await pilot.press("question_mark", "escape")
            await pilot.resize_terminal(79, 24)
            await pilot.press("p", "r")
            assert app.screen.id == "guard"
            await pilot.resize_terminal(80, 24)
            await app.workers.wait_for_complete()
            assert services.readers == before
            assert "Paused" in rendered(app)
            await pilot.click("#logs-follow")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "after pause" in rendered(app)
            assert "latest" not in rendered(app)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["gone", "name", "daemon", "endpoint", "denied", "stale"])
def test_logs_stop_reading_bound_service_when_inspection_loses_identity(change: str) -> None:
    async def run() -> None:
        services = Services()
        app = LauncherApp(services, instances=services)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("enter")
            before = services.readers.copy()
            if change == "denied":
                services.failure = Problem(Reason.DENIED, "Docker unavailable")
            elif change == "stale":
                services.fresh = False
            elif change == "gone":
                services.rows = ()
            else:
                key = SECOND if change == "name" else replace(FIRST, **{change: "other"})
                services.rows = (service(key),)

            app.poll()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "unavailable" in rendered(app)
            assert "Loading [bold]" not in rendered(app)
            assert services.readers == before
            await pilot.press("escape", "enter")
            assert len(app.screen_stack) == 1
            if change != "stale":
                assert app.table.selected is None
            assert services.readers == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad", [service(replace(FIRST, container="a" * 12)), replace(service(FIRST), key=SECOND.key)]
)
def test_logs_refuse_dispatch_when_identity_is_short_or_inconsistent(bad: Row) -> None:
    async def run() -> None:
        services = Services()
        services.rows = (bad,)
        app = LauncherApp(services, instances=services)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("enter")

            assert not services.readers
            assert app.screen.id != "logs"

    asyncio.run(run())


def test_logs_discard_late_callback_when_reader_replaced() -> None:
    started, release, finished = Event(), Event(), Event()

    class Slow(Services):
        def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]:
            if instance == FIRST:
                started.set()
                assert release.wait(5)
                finished.set()
                return ("stale result",)
            return super().logs(instance, limit)

    async def run() -> None:
        services = Slow()
        app = LauncherApp(services, instances=services)
        async with app.run_test() as pilot:
            try:
                await select_workspace(pilot, app, Workspace.INSTANCES)
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 2)
                await pilot.press("escape", "down", "enter")
            finally:
                release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Loading [bold]" in rendered(app)
            assert "stale result" not in rendered(app)
            assert services.readers[-1][0] == SECOND

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_logs_preserve_scroll_and_recheck_identity_when_resuming_after_replacement(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services = Services()
        services.history = tuple(f"event {index:03}" for index in range(80))
        app = LauncherApp(services, instances=services)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "event 079" in rendered(app)
            await pilot.press("p")
            await wait_until(pilot, lambda: "Paused" in rendered(app), "paused logs")
            log = app.screen.query_one(RichLog)
            assert await pilot.click(log)
            await pilot.press("home")
            await wait_until(pilot, lambda: "event 000" in rendered(app), "start of log tail")
            await pilot.press("down")
            await wait_until(pilot, lambda: "event 000" not in rendered(app), "one-line log scroll")
            assert "event 001" in rendered(app)

            await pilot.press("r")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "event 000" not in rendered(app)
            assert "event 001" in rendered(app)
            before = services.readers.copy()
            services.rows = (service(SECOND),)
            services.history = ("replacement",)
            app.poll()
            await pilot.press("question_mark", "escape")

            assert "Paused" in rendered(app)
            assert "event 000" not in rendered(app)
            assert "event 001" in rendered(app)
            assert "event 079" not in rendered(app)
            assert services.readers == before
            await pilot.press("f")
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = rendered(app)
            assert "replaced" in screen
            assert "event 001" not in screen
            assert "replacement" not in screen
            assert services.readers == before
            assert app.focused is app.screen.query_one("#logs-back")
            await pilot.press("enter")
            assert len(app.screen_stack) == 1
            assert app.table.selected is None

    asyncio.run(run())


def test_logs_return_to_same_launch_without_following_when_tail_access_denied() -> None:
    class Denied(Services):
        def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]:
            self.readers.append((instance, limit))
            raise Problem(Reason.DENIED, "Log access denied")

    async def run() -> None:
        services = Denied()
        app = LauncherApp(services, instances=services)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            screen = check_bar(app)
            assert "Log access denied" in screen
            assert "Following" not in screen
            assert "Pause" not in screen
            assert app.focused is app.screen.query_one("#logs-back")
            await pilot.press("p", "f", "enter")
            assert len(app.screen_stack) == 1
            assert app.table.selected == services.rows[1]
            assert services.readers == [(SECOND, 200)]

    asyncio.run(run())


def test_logs_redact_credentials_and_render_untrusted_text_literally(tmp_path: Path) -> None:
    class Untrusted(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("container", "logs"):
                return Result(0, "Authorization: Bearer mock-value\n[bold]\x1b[31mready\u202e\n")
            return super().__call__(argv, foreground=foreground)

    run = Untrusted()
    backend, profile = prepared(tmp_path, run)
    instance = start(backend, profile)
    app = interface(backend)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await activate(pilot, False, "", "enter")

            screen = rendered(app)
            assert "[redacted]" in screen
            assert "mock-value" not in screen
            assert "[bold]ready" in screen
            assert "[31m" not in screen
            assert "\u202e" not in screen
            await activate(pilot, False, "", "escape")
            assert run.processes[instance.container].status == "running"
            assert "stop" not in run.effects

    asyncio.run(exercise())
