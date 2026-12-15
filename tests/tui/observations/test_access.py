import asyncio
from contextlib import nullcontext
from threading import Event

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Finding, Workspace
from llm_recipes.domain.contracts import Reason
from llm_recipes.tui.app import LauncherApp
from tests.tui.observations.test_inspection import Checks
from tests.tui.shell.test_shell import check_bar, rendered


class Access(Checks):
    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        self.inspections.append((scope, target))
        if self.blocked:
            return (Finding("GPU", "warning", "Challenge needed", 3, Reason.INTERACTIVE),)
        return (Finding("GPU", "info", "Accessible", 4),)


def test_authenticate_retries_only_store_diagnostics_from_palette_after_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        checks = Access()
        checks.blocked = True
        attempts: list[str] = []

        def authenticate() -> None:
            attempts.append("challenge")
            if len(attempts) == 1:
                raise KeyboardInterrupt
            checks.blocked = False

        app = LauncherApp(checks, authenticate=authenticate)
        monkeypatch.setattr(app, "suspend", nullcontext)
        async with app.run_test() as pilot:
            await pilot.press("d", "r", "ctrl+p")
            assert checks.inspections == [("store", "")] * 2
            assert not attempts
            choices = app.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("diagnostics.authenticate")
            await pilot.press("enter")
            assert "Authentication cancelled" in rendered(app)
            assert len(checks.inspections) == 2
            check_bar(app)

            await pilot.click("#diagnostics-authenticate")

            assert "Accessible" in rendered(app)
            assert checks.inspections == [("store", "")] * 3
            assert checks.calls == [Workspace.PROFILES]
            assert attempts == ["challenge"] * 2

    asyncio.run(run())


class LateChecks(Checks):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()
        self.finished = Event()

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        if target == "a":
            self.started.set()
            assert self.release.wait(5)
            self.finished.set()
        return (Finding(scope, "info", f"Result for {target}", 1),)


def test_diagnose_discards_late_response_when_selection_changes_after_back() -> None:
    async def run() -> None:
        checks = LateChecks()
        app = LauncherApp(checks)
        async with app.run_test() as pilot:
            try:
                await pilot.press("d")
                assert await asyncio.to_thread(checks.started.wait, 2)
                await pilot.press("escape", "down", "d")
                assert "Result for b" in rendered(app)
            finally:
                checks.release.set()
            assert await asyncio.to_thread(checks.finished.wait, 2)
            await pilot.pause()

            assert "Result for a" not in rendered(app)
            assert "Result for b" in rendered(app)

    asyncio.run(run())
