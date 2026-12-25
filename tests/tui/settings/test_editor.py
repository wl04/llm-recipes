import asyncio
from dataclasses import replace

import pytest
from textual.pilot import Pilot
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Collapsible, Input, Select

from llm_recipes.adapters.tabbyapi.commands import SETTINGS as TABBYAPI_SETTINGS
from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.settings import resolve
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.settings.editor import SettingsEditor
from tests.tui.navigation import focus_control, press_button
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, rendered
from tests.tui.waits import wait_until

CONTEXT = Setting("context", "Context", "int", 8, "Tokens per slot", ("restart",), "tokens", 1, 32)
VISION = Setting("vision", "Vision", "bool", False, "Enable projector", ("prepare",))
PROJECTOR = Setting(
    "projector", "Projector", "str", "", "Model path", ("prepare",), requires=(("vision", True),)
)


async def apply_draft(pilot: Pilot[None], editor: SettingsEditor) -> None:
    await press_button(pilot, editor.query_one("#settings-apply", Button))


def test_apply_requires_focused_button_when_draft_field_has_focus() -> None:
    async def run() -> None:
        results: list[Options | None] = []
        editor = SettingsEditor((CONTEXT,), (), lambda _: None)
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await app.push_screen(editor, results.append)
            field = editor.query_one(Input)
            assert await pilot.click(field)
            await pilot.press("ctrl+a", "ctrl+k", "1", "2")
            assert field.value == "12"

            await pilot.press("ctrl+enter")

            assert app.screen is editor
            assert app.focused is field
            assert not results
            await apply_draft(pilot, editor)
            assert results == [(("context", 12),)]

    asyncio.run(run())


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
            apply = editor.query_one("#settings-apply", Button)
            await focus_control(pilot, apply)
            await pilot.resize_terminal(60, 20)
            assert app.screen.id == "guard"
            await pilot.press("enter", "escape", "x")
            assert not results
            await pilot.resize_terminal(*size)
            assert editor.focused is apply
            await pilot.press("enter")

            assert results == [validated[-1]]
            assert dict(validated[-1]) == {
                "context": 12,
                "vision": True,
                "projector": "rpm?",
                "old": "[blue]value",
            }
            assert draft == (("context", 12), ("old", "[blue]value"))

    asyncio.run(run())


def test_quit_warns_about_unapplied_settings_when_the_editor_is_covered() -> None:
    async def run() -> None:
        results: list[Options | None] = []
        editor = SettingsEditor((CONTEXT,), (), lambda _: None)
        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            field = editor.query_one(Input)
            field.value = "12"
            await pilot.resize_terminal(60, 20)

            await pilot.press("ctrl+q")
            await app.workers.wait_for_complete()

            assert "Unsaved settings" in rendered(app)
            assert "No unsaved changes" not in rendered(app)
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            assert app.screen is editor
            assert field.value == "12"
            assert not results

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
            await apply_draft(pilot, editor)
            assert "Multiple of 4" in rendered(app)
            assert not results
            app.screen.query_one(Input).value = "12"
            await apply_draft(pilot, editor)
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
            await pilot.press("end", "9")
            await apply_draft(pilot, editor)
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
            editor = SettingsEditor(fields, draft, lambda _: None)
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert "Q2" in rendered(app)
            assert "Unsupported" in rendered(app)
            assert "Factor" not in rendered(app)
            await pilot.click(Collapsible, offset=(3, 1))
            await pilot.press("tab")
            assert app.focused is app.screen.query_one(Input)
            assert "Factor" in rendered(app)
            await pilot.press("end", "5")
            await apply_draft(pilot, editor)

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
            editor = SettingsEditor((field,), (), lambda _: None)
            await app.push_screen(editor, results.append)
            await pilot.pause()
            await pilot.click(Select)
            await pilot.press("down", "enter")
            await apply_draft(pilot, editor)

            assert results == [(("mode", "1"),)]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_apply_keeps_explicit_correction_after_disabling_prerequisite(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        fields = (VISION, PROJECTOR)
        draft: Options = (("vision", True), ("projector", "old"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            editor = SettingsEditor(fields, draft, validate)
            await app.push_screen(editor, results.append)
            await pilot.pause()
            await pilot.click(Input)
            await pilot.press("end", "backspace", "backspace", "backspace")
            await pilot.click(Checkbox)
            assert "Requires Vision: Enabled" in rendered(app)
            await apply_draft(pilot, editor)

            assert results == [(("vision", False), ("projector", ""))]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_apply_focuses_kept_child_after_disabling_prerequisite(size: tuple[int, int]) -> None:
    async def run() -> None:
        fields = (VISION, PROJECTOR)
        draft: Options = (("vision", True), ("projector", "old"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert await pilot.click(Checkbox)
            await apply_draft(pilot, editor)

            assert not results
            assert app.focused is editor.query_one(Input)
            screen = rendered(app)
            for text in ("Projector", "Requires Vision: Enabled", "Reset this value"):
                assert text in screen

            assert await pilot.click(Checkbox)
            assert await pilot.click("#settings-apply")
            assert results == [draft]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_apply_keeps_invalid_child_editable_when_prerequisite_is_off(size: tuple[int, int]) -> None:
    async def run() -> None:
        fields = (VISION, replace(CONTEXT, requires=(("vision", True),)))
        draft: Options = (("vision", True), ("context", 16))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert await pilot.click(Input)
            await pilot.press("end", "9")
            assert await pilot.click(Checkbox)
            assert await pilot.click("#settings-apply")

            control = editor.query_one(Input)
            assert not results
            assert app.focused is control
            assert control.value == "169"
            assert "Maximum: 32" in rendered(app)
            assert "Requires Vision: Enabled" in rendered(app)

            await pilot.press("end", "backspace", "backspace", "backspace", "8")
            await apply_draft(pilot, editor)
            assert results == [(("vision", False), ("context", 8))]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("use_pointer", [False, True], ids=["keyboard", "pointer"])
def test_apply_resets_only_conflicting_tabbyapi_precision(
    size: tuple[int, int], use_pointer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    async def run() -> None:
        draft: Options = (("draft", True), ("draft_bits", 5), ("context", 8192), ("cache_bits", 6))
        results: list[Options | None] = []
        attempts: list[Options] = []

        def validate(options: Options) -> None:
            attempts.append(options)
            resolve(TABBYAPI_SETTINGS, options)

        app = LauncherApp(Catalog())
        app.theme = "textual-light" if use_pointer else "textual-dark"
        editor = SettingsEditor(TABBYAPI_SETTINGS, draft, validate)
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            advanced = editor.query_one(Collapsible)
            assert advanced.collapsed
            if use_pointer:
                assert await pilot.click(Checkbox)
                assert await pilot.click("#settings-apply")
            else:
                await focus_control(pilot, editor.query_one(Checkbox))
                await pilot.press("space")
                await apply_draft(pilot, editor)

            assert not results
            assert attempts == [
                (("draft", False), ("draft_bits", 5), ("context", 8192), ("cache_bits", 6))
            ]
            precision = editor.fields["draft_bits"]
            await wait_until(
                pilot,
                lambda: (
                    app.focused is precision.query_one(Select)
                    and "Reset this value" in rendered(app)
                ),
                "focused precision and visible reset action",
            )
            assert not advanced.collapsed
            screen = rendered(app)
            assert "Draft conversion precision" in screen
            assert "Requires Draft model: Enabled" in screen
            assert "Reset this value" in screen

            if use_pointer:
                assert await pilot.click(precision.query_one(".setting-reset"))
                assert await pilot.click("#settings-apply")
            else:
                await pilot.press("tab", "enter")
                await apply_draft(pilot, editor)
            assert results == [(("draft", False), ("context", 8192), ("cache_bits", 6))]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_back_discards_unresolved_dependent_edit_after_resize(
    size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        fields = (VISION, PROJECTOR)
        draft: Options = (("vision", True), ("projector", "old"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert await pilot.click(Checkbox)
            await apply_draft(pilot, editor)
            control = editor.query_one(Input)
            assert app.focused is control
            assert app.no_color
            reset = editor.fields["projector"].query_one(".setting-reset")
            await pilot.press("tab")
            assert app.focused is reset
            assert reset.styles.text_style.reverse
            assert not reset.styles.text_style.underline
            await pilot.press("shift+tab")
            assert app.focused is control

            for undersized in ((79, 24), (80, 23)):
                await pilot.resize_terminal(*undersized)
                await pilot.press("tab", "enter", "escape")
                assert not results
                await pilot.resize_terminal(*size)
                assert app.focused is control
                assert "Requires Vision: Enabled" in rendered(app)
                assert control.value == "old"

            assert await pilot.click("#settings-back")
            assert "Discard edits" in rendered(app)
            assert not results
            assert await pilot.click("#settings-discard")
            assert results == [None]

    asyncio.run(run())


def test_apply_focuses_reset_when_retained_child_has_no_editable_control() -> None:
    async def run() -> None:
        fields = (VISION, replace(CONTEXT, requires=(("vision", True),)))
        draft: Options = (("vision", False), ("context", "legacy"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            await apply_draft(pilot, editor)

            assert not results
            assert app.focused is editor.fields["context"].query_one(".setting-reset")
            screen = rendered(app)
            assert 'Unsupported / retained: "legacy"' in screen
            assert "Invalid setting type or choice" in screen

            await pilot.press("enter")
            await apply_draft(pilot, editor)
            assert results == [(("vision", False),)]

    asyncio.run(run())


def test_reset_leaves_override_unchanged_when_advanced_collapses_before_dispatch() -> None:
    async def run() -> None:
        fields = (VISION, replace(PROJECTOR, advanced=True))
        draft: Options = (("vision", True), ("projector", "old"))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert await pilot.click(Checkbox)
            await apply_draft(pilot, editor)
            await wait_until(pilot, lambda: "Requires Vision" in rendered(app), "visible conflict")
            advanced = editor.query_one(Collapsible)
            reset = editor.fields["projector"].query_one(".setting-reset", Button)

            reset.press()
            advanced.collapsed = True
            await pilot.pause()

            assert "Requires Vision" not in rendered(app)
            assert not results
            assert await pilot.click(Checkbox)
            await apply_draft(pilot, editor)
            assert results == [draft]

    asyncio.run(run())


def test_apply_skips_focus_when_advanced_collapses(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        fields = (VISION, replace(PROJECTOR, advanced=True))
        draft: Options = (("vision", True), ("projector", "old"))

        def validate(options: Options) -> None:
            resolve(fields, options)

        app = LauncherApp(Catalog())
        editor = SettingsEditor(fields, draft, validate)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor)
            await pilot.pause()
            assert await pilot.click(Checkbox)
            advanced = editor.query_one(Collapsible)
            child = advanced.query_one(Input)
            hidden_focus: list[Widget] = []
            set_focus = editor.set_focus

            def track_focus(widget: Widget | None, scroll_visible: bool = True) -> None:
                if widget is child and advanced.collapsed:
                    hidden_focus.append(child)
                set_focus(widget, scroll_visible=scroll_visible)

            monkeypatch.setattr(editor, "set_focus", track_focus)
            editor.action_apply()
            advanced.call_after_refresh(setattr, advanced, "collapsed", True)
            await pilot.pause()

            assert advanced.collapsed
            assert not hidden_focus

    asyncio.run(run())


def test_apply_preserves_sparse_overrides_and_explicit_defaults_when_untouched() -> None:
    async def run() -> None:
        draft: Options = (("vision", False), ("projector", ""))
        results: list[Options | None] = []
        validated: list[Options] = []
        editor = SettingsEditor((CONTEXT, VISION, PROJECTOR), draft, validated.append)
        app = LauncherApp(Catalog())
        async with app.run_test(size=(120, 30)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()

            assert "Requires Vision: Enabled" in rendered(app)
            assert "(draft)" in rendered(app)
            assert not editor.has_changes
            await apply_draft(pilot, editor)

            assert validated == [draft]
            assert results == [draft]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_reset_removes_explicit_default_and_warns_before_discard(size: tuple[int, int]) -> None:
    async def run() -> None:
        draft: Options = (("context", 8), ("vision", True))
        results: list[Options | None] = []
        editor = SettingsEditor((CONTEXT, VISION), draft, lambda _: None)
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()

            assert await pilot.click(editor.fields["context"].reset_button)
            assert "tokens (default)" in rendered(app)
            await pilot.press("escape")

            assert "Discard edits" in rendered(app)
            assert not results
            await apply_draft(pilot, editor)
            assert results == [(("vision", True),)]

    asyncio.run(run())


def test_reset_removes_only_selected_unknown_override_with_inline_context() -> None:
    async def run() -> None:
        draft: Options = (("old", "[red]raw"), ("context", 12), ("other", 3))
        results: list[Options | None] = []
        editor = SettingsEditor((CONTEXT,), draft, lambda _: None, inline=frozenset({"context"}))
        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            assert "[red]raw" in rendered(app)
            assert "other = 3" in rendered(app)
            assert not editor.fields
            reset = editor.query_one(".setting-reset", Button)

            await pilot.resize_terminal(79, 24)
            reset.press()
            await pilot.pause()
            await pilot.resize_terminal(80, 24)
            assert not editor.has_changes
            await press_button(pilot, reset)

            assert editor.has_changes
            assert "[red]raw" not in rendered(app)
            assert "other = 3" in rendered(app)
            await apply_draft(pilot, editor)
            assert results == [(("context", 12), ("other", 3))]

    asyncio.run(run())


@pytest.mark.parametrize("conversion", [True, False, None])
@pytest.mark.parametrize("size", [*PRINCIPAL, (160, 45)])
def test_settings_offers_precision_only_for_converted_inline_draft(
    conversion: bool | None, size: tuple[int, int]
) -> None:
    async def run() -> None:
        draft: Options = (("draft", True), ("context", 8192))
        results: list[Options | None] = []
        editor = SettingsEditor(
            TABBYAPI_SETTINGS,
            draft,
            lambda _: None,
            inline=frozenset({"context", "draft", "cache_bits"}),
            conversion=conversion,
        )
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            screen = rendered(app)
            assert "Maximum tokens" not in screen
            assert "Draft model" not in screen
            assert "KV cache precision" not in screen
            if conversion:
                assert "Draft conversion precision" in screen
                assert "bits/weight (default)" in screen
                await focus_control(pilot, editor.query_one(Select))
                await pilot.press("enter", "down", "enter")
                await apply_draft(pilot, editor)
                assert results == [(*draft, ("draft_bits", 5))]
            else:
                assert not editor.fields
                assert "No advanced settings" in screen
                await apply_draft(pilot, editor)
                assert results == [draft]

    asyncio.run(run())


@pytest.mark.parametrize("conversion", [False, None])
def test_reset_removes_retained_inactive_precision_without_editing_inline_fields(
    conversion: bool | None,
) -> None:
    async def run() -> None:
        draft: Options = (("draft", True), ("draft_bits", 4), ("cache_bits", 6))
        results: list[Options | None] = []
        editor = SettingsEditor(
            TABBYAPI_SETTINGS,
            draft,
            lambda _: None,
            inline=frozenset({"context", "draft", "cache_bits"}),
            conversion=conversion,
        )
        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            screen = rendered(app)
            assert "Draft conversion precision" in screen
            assert "Inactive" in screen
            assert editor.fields["draft_bits"].control is None
            assert not editor.has_changes

            assert await pilot.click(".setting-reset")

            assert "No advanced settings" in rendered(app)
            await apply_draft(pilot, editor)
            assert results == [(("draft", True), ("cache_bits", 6))]

    asyncio.run(run())


def test_apply_focuses_precision_reset_when_inline_prerequisite_defaults_to_disabled() -> None:
    async def run() -> None:
        draft: Options = (("draft_bits", 5), ("context", 8192))
        results: list[Options | None] = []

        def validate(options: Options) -> None:
            resolve(TABBYAPI_SETTINGS, options)

        editor = SettingsEditor(
            TABBYAPI_SETTINGS, draft, validate, inline=frozenset({"context", "draft", "cache_bits"})
        )
        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(editor, results.append)
            await pilot.pause()
            await apply_draft(pilot, editor)

            assert not results
            assert app.focused is editor.query_one(".setting-reset", Button)
            assert "Requires Draft model: Enabled" in rendered(app)
            assert "Unmet setting prerequisite" in rendered(app)
            await pilot.press("enter")
            await apply_draft(pilot, editor)
            assert results == [(("context", 8192),)]

    asyncio.run(run())
