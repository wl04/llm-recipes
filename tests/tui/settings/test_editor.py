import asyncio
from dataclasses import replace

import pytest
from textual.widgets import Checkbox, Collapsible, Input, Select

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.settings.editor import SettingsEditor
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, rendered

CONTEXT = Setting("context", "Context", "int", 8, "Tokens per slot", ("restart",), "tokens", 1, 32)
VISION = Setting("vision", "Vision", "bool", False, "Enable projector", ("prepare",))
PROJECTOR = Setting(
    "projector", "Projector", "str", "", "Model path", ("prepare",), requires=(("vision", True),)
)


@pytest.mark.parametrize("size", PRINCIPAL)
def test_apply_validates_whole_draft_before_returning_only_explicit_edits(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        results: list[Options | None] = []
        validated: list[Options] = []

        def validate(options: Options) -> None:
            validated.append(options)
            if not dict(options).get("projector"):
                raise Problem(Reason.INVALID, "[red]Choose a projector")

        draft: Options = (("context", 12), ("old", "[blue]value"))
        editor = SettingsEditor((CONTEXT, VISION, PROJECTOR), draft, validate)
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            screen = rendered(app)
            for label in ("tokens", "restart", "default", "[blue]value", "Unsupported"):
                assert label in screen
            assert "Model path" not in screen
            await pilot.click(Checkbox)
            assert "Model path" in rendered(app)
            await pilot.click("#settings-apply")

            assert not results
            assert "[red]Choose a projector" in rendered(app)
            assert dict(validated[-1])["vision"] is True
            await pilot.press("shift+tab", "shift+tab")
            assert isinstance(app.focused, Input)
            await pilot.press("r", "p", "m", "question_mark")
            await pilot.resize_terminal(60, 20)
            await pilot.press("ctrl+enter", "escape", "x")
            assert not results
            await pilot.resize_terminal(*size)
            await pilot.press("ctrl+enter")

            assert results == [validated[-1]]
            assert dict(validated[-1]) == {
                "context": 12,
                "vision": True,
                "projector": "rpm?",
                "old": "[blue]value",
            }
            assert draft == (("context", 12), ("old", "[blue]value"))

    asyncio.run(run())


def test_apply_requires_release_increment_before_submitting_numeric_edits() -> None:
    async def run() -> None:
        results: list[Options | None] = []
        editor = SettingsEditor((replace(CONTEXT, multiple_of=4),), (), lambda _: None)
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            app.screen.query_one(Input).value = "9"
            await pilot.press("ctrl+enter")
            assert "Multiple of 4" in rendered(app)
            assert not results
            app.screen.query_one(Input).value = "12"
            await pilot.press("ctrl+enter")
            assert results == [(("context", 12),)]

    asyncio.run(run())


def test_apply_rejects_invalid_number_and_confirms_discard_after_change() -> None:
    async def run() -> None:
        results: list[Options | None] = []
        validated: list[Options] = []
        editor = SettingsEditor((CONTEXT,), (), validated.append)
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            await pilot.click(Input)
            await pilot.press("end", "9", "ctrl+enter")
            assert "32" in rendered(app)
            assert not results
            assert not validated
            await pilot.press("escape")
            assert "Discard edits" in rendered(app)
            assert not results
            await pilot.click("#settings-discard")

            assert results == [None]
            assert not validated

    asyncio.run(run())


def test_apply_preserves_exact_unsupported_values_with_advanced_fields() -> None:
    async def run() -> None:
        fields = (
            Setting("cache", "Cache", "choice", "Q4", "Cache type", (), choices=("Q4", "Q8")),
            Setting("adapter", "Adapter", "native", "none", "Opaque", ()),
            Setting("scale", "Scale", "float", 0.5, "Factor", (), advanced=True),
        )
        draft: Options = (("cache", "Q2"), ("adapter", 1))
        results: list[Options | None] = []
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await app.push_screen(SettingsEditor(fields, draft, lambda _: None), results.append)
            await pilot.pause()
            assert "Q2" in rendered(app)
            assert "Unsupported" in rendered(app)
            assert "Factor" not in rendered(app)
            await pilot.click(Collapsible, offset=(3, 1))
            await pilot.press("tab")
            assert app.focused is app.screen.query_one(Input)
            assert "Factor" in rendered(app)
            await pilot.press("end", "5", "ctrl+enter")

            assert len(results) == 1
            assert results[0]
            assert dict(results[0]) == {"cache": "Q2", "adapter": 1, "scale": 0.55}

    asyncio.run(run())


def test_apply_returns_typed_choice_when_labels_match() -> None:
    async def run() -> None:
        field = Setting("mode", "Mode", "choice", 1, "Type", (), choices=(1, "1"))
        results: list[Options | None] = []
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await app.push_screen(SettingsEditor((field,), (), lambda _: None), results.append)
            await pilot.pause()
            await pilot.click(Select)
            await pilot.press("down", "enter", "ctrl+enter")

            assert results == [(("mode", "1"),)]

    asyncio.run(run())


def test_apply_keeps_explicit_correction_after_disabling_prerequisite() -> None:
    from llm_recipes.domain.settings import resolve

    async def run() -> None:
        fields = (VISION, PROJECTOR)
        draft: Options = (("vision", True), ("projector", "old"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(SettingsEditor(fields, draft, validate), results.append)
            await pilot.pause()
            await pilot.click(Input)
            await pilot.press("end", "backspace", "backspace", "backspace")
            await pilot.click(Checkbox)
            assert "Model path" not in rendered(app)
            await pilot.press("ctrl+enter")

            assert results == [(("vision", False), ("projector", ""))]

    asyncio.run(run())
