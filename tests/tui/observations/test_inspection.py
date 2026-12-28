import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from threading import Event

import pytest
from textual.widgets import OptionList, Tabs

from llm_recipes.application.contracts import Finding, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, check_bar, rendered
from tests.tui.waits import wait_until


class Checks(Catalog):
    def __init__(self) -> None:
        super().__init__()
        self.inspections: list[tuple[str, str]] = []
        self.blocked = False

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = super().observe(scope, subject)
        if self.blocked:
            return replace(snapshot, problem=Reason.INTERACTIVE, rows=(), offline=True)
        return replace(snapshot, offline=True)

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        self.inspections.append((scope, target))
        return (
            Finding("mount", "error", "Missing volume", 1, Reason.MISSING),
            Finding("GPU", "error", "Probe denied", 1, Reason.DENIED, fresh=False),
            Finding(
                "weights",
                "warning",
                "[red]Replaced\x1b[31m",
                2,
                Reason.CHANGED,
                "old",
                "new",
                "Review file",
            ),
        )


@pytest.mark.parametrize("size", PRINCIPAL)
def test_diagnostics_shows_scoped_evidence_without_repair_when_offline(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        checks = Checks()
        app = LauncherApp(checks)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            await pilot.press("down", "ctrl+o")
            assert not checks.inspections
            choices = app.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("shell.diagnostics")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert checks.inspections == [("model", "b")]
            page = rendered(app)
            for text in (
                "Offline",
                "model",
                "Missing volume",
                "Probe denied",
                "stale",
                "warning",
                "[red]Replaced",
                "Expected: old",
                "Observed: new",
                "Review file",
            ):
                assert text in page
            assert "[31m" not in page
            check_bar(app)
            await pilot.press("r", "escape")
            assert checks.inspections == [("model", "b"), ("model", "b")]
            assert app.focused is app.table
            assert app.table.cursor_row == 1

    asyncio.run(run())


def test_authenticate_repeats_only_blocked_inventory_after_foreground_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = Checks()
    checks.blocked = True
    events: list[str] = []

    @contextmanager
    def suspend() -> Iterator[None]:
        events.append("suspend")
        try:
            yield
        finally:
            events.append("restore")

    def authenticate() -> None:
        events.append("authenticate")
        if len(events) == 2:
            raise Problem(Reason.DENIED, "Challenge cancelled")
        checks.blocked = False

    async def run() -> None:
        app = LauncherApp(checks, authenticate=authenticate)
        monkeypatch.setattr(app, "suspend", suspend)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("r")
            assert not events
            assert "Authenticate and inspect" in rendered(app)
            check_bar(app)
            await pilot.press("a")
            assert events == ["suspend", "authenticate", "restore"]
            assert "Challenge cancelled" in rendered(app)
            await pilot.resize_terminal(120, 30)
            assert "Challenge cancelled" in rendered(app)
            assert app.focused is app.table
            assert len(checks.calls) == 2
            await pilot.click("#shell-authenticate")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert events == ["suspend", "authenticate", "restore"] * 2
            assert checks.calls == [Workspace.PROFILES] * 3
            assert not checks.inspections
            assert "Authenticate and inspect" not in rendered(app)
            assert "Offline" in rendered(app)
            assert "Beta" in rendered(app)

    asyncio.run(run())


class Slow(Catalog):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        result = super().observe(scope, subject)
        if scope == Workspace.INSTANCES:
            self.started.set()
            assert self.release.wait(5)
        return result


def test_workspace_focuses_inventory_when_active_tab_is_clicked_during_loading() -> None:
    async def run() -> None:
        catalog = Slow()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await wait_until(pilot, lambda: app.focused is app.table, "initial inventory focus")
            tab = app.tabs.get_tab(Workspace.INSTANCES)
            try:
                assert await pilot.click(tab)
                assert await asyncio.to_thread(catalog.started.wait, 2)
                assert await pilot.click(tab)
                assert app.table.loading
            finally:
                catalog.release.set()
            await wait_until(pilot, lambda: not app.table.loading, "Instances inventory")

            await pilot.press("down")
            assert app.table.selected == catalog.rows[1]
            await pilot.press("enter")
            assert app.screen.id == "details"
            assert "Beta" in rendered(app)

    asyncio.run(run())


def test_refresh_coalesces_manual_reads_and_discards_hidden_results_during_navigation() -> None:
    async def run() -> None:
        catalog = Slow()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await wait_until(pilot, lambda: app.focused is app.table, "initial inventory focus")
            tab_strip = app.tabs.query_one(Tabs)
            try:
                assert await pilot.click(app.tabs.get_tab(Workspace.INSTANCES))
                assert await asyncio.to_thread(catalog.started.wait, 2)
                await pilot.press("r", "r", "r", "r")
                assert catalog.calls.count(Workspace.INSTANCES) == 2
                assert await pilot.click(app.tabs.get_tab(Workspace.PROFILES))
                await pilot.pause()
                assert app.table.loading
                await pilot.press("tab")
                assert app.focused is tab_strip
                assert catalog.calls.count(Workspace.PROFILES) == 1
            finally:
                catalog.release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert catalog.calls.count(Workspace.PROFILES) == 2
            assert app.tables[Workspace.INSTANCES].snapshot is None
            assert app.focused is tab_strip
            await pilot.press("tab")
            assert app.screen.focused is app.table

    asyncio.run(run())


def test_poll_refreshes_only_visible_active_inventory_until_terminal() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.poll()
            assert await pilot.click(app.tabs.get_tab(Workspace.INSTANCES))
            app.poll()
            await app.workers.wait_for_complete()
            assert catalog.calls == [Workspace.PROFILES] + [Workspace.INSTANCES] * 2
            assert await pilot.click(app.tabs.get_tab(Workspace.JOBS))
            await pilot.press("question_mark")
            app.poll()
            await pilot.press("escape")
            catalog.rows = (Row("a", "2", "Done", "succeeded"),)
            app.poll()
            await app.workers.wait_for_complete()
            app.poll()
            await pilot.pause()

            assert catalog.calls.count(Workspace.JOBS) == 3
            assert "Done" in rendered(app)

    asyncio.run(run())
