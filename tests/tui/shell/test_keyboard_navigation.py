"""Check real keyboard traversal independently of launcher action availability."""

import asyncio
from unittest.mock import patch

from textual.app import App, ComposeResult
from textual.widgets import Button

from tests.tui.navigation import focus_control


class Controls(App[None]):
    def compose(self) -> ComposeResult:
        for label in ("First", "Second", "Third", "Last"):
            yield Button(label)


def test_focus_control_uses_shorter_direction_and_prefers_tab_on_ties() -> None:
    async def exercise() -> None:
        app = Controls()
        async with app.run_test() as pilot:
            first, second, _, last = app.screen.focus_chain
            assert first.has_focus

            with patch.object(pilot, "press", wraps=pilot.press) as press:
                await focus_control(pilot, last)
                assert last.has_focus
                press.assert_awaited_once_with("shift+tab")

                press.reset_mock()
                await focus_control(pilot, second)
                assert second.has_focus
                assert [call.args for call in press.await_args_list] == [("tab",), ("tab",)]

                press.reset_mock()
                await focus_control(pilot, second)
                press.assert_not_awaited()

    asyncio.run(exercise())


def test_focus_control_preserves_explicit_direction_when_other_route_is_shorter() -> None:
    async def exercise() -> None:
        app = Controls()
        async with app.run_test() as pilot:
            first, _, _, last = app.screen.focus_chain
            assert first.has_focus

            with patch.object(pilot, "press", wraps=pilot.press) as press:
                await focus_control(pilot, last, key="tab")
                assert last.has_focus
                assert [call.args for call in press.await_args_list] == [("tab",)] * 3

                press.reset_mock()
                await focus_control(pilot, first, key="shift+tab")
                assert first.has_focus
                assert [call.args for call in press.await_args_list] == [("shift+tab",)] * 3

    asyncio.run(exercise())
