import asyncio

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, OptionList

from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.observations.inspection import Inspection, bindings
from tests.tui.instances.test_managed import settle
from tests.tui.reviews.test_review import Planner


class Choices(Inspection[str]):
    BINDINGS = bindings("versions")

    def __init__(self, app: LauncherApp) -> None:
        super().__init__("versions", app.reads, False, lambda: "Choose", self.show_choices)

    def show_choices(self, title: str) -> None:
        self.present(title, "Ready", actions=("install", "build", "verify", "build_verify"))

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Input()
            yield self.body
            yield self.bar


def test_form_preserves_printable_input_and_exposes_overflow_at_minimum_size() -> None:
    app = LauncherApp(Planner())

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            form = Choices(app)
            app.push_screen(form)
            await settle(pilot)
            await pilot.press("a", "b", "v", "r", "question_mark", "enter")
            assert app.screen is form
            assert form.query_one(Input).value == "abvr?"
            assert await pilot.click("#versions-more")
            assert app.screen.id == "more"
            assert app.screen.query_one(OptionList).get_option_index("versions.verify") >= 0
            await pilot.press("escape")
            assert app.screen is form
            assert form.query_one(Input).value == "abvr?"

    asyncio.run(exercise())
