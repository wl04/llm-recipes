"""Choose canonical test targets without changing the recipe library."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from recipe_library import observe_catalog, observe_library
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Input, SelectionList, Static


@dataclass(frozen=True)
class CandidateTestSelection:
    recipe_ids: tuple[str, ...]
    data_root: str


class CandidateTestPicker(Vertical):
    """Select compatible members or explicit one-off targets for one review."""

    DEFAULT_CSS = """
    CandidateTestPicker { height: auto; }
    #candidate-targets { height: 3; border: none; padding: 0; }
    #candidate-root-row, #candidate-picker-actions { height: 1; }
    #candidate-root-row Static { width: auto; }
    #candidate-data-root { width: 1fr; }
    #candidate-picker-actions Button { width: 1fr; min-width: 0; margin-right: 1; }
    #candidate-archived { display: none; }
    #candidate-picker-note { height: auto; }
    """

    class Changed(Message):
        """The recipe IDs or data root changed."""

    def __init__(
        self, recipes: Path, prefix: Path, family: str, data_root: Path, *, autostart: bool = True
    ) -> None:
        super().__init__()
        self._recipes = recipes
        self._prefix = prefix
        self._family = family
        self._default_root = data_root
        self._member_ids: tuple[str, ...] = ()
        self._archived_options: list[tuple[str, str]] = []
        self._autostart = autostart
        self._started = False

    def compose(self) -> ComposeResult:
        yield Static("Test recipes (optional)")
        with Horizontal(id="candidate-root-row"):
            yield Static("Data root: ")
            yield Input(
                str(self._default_root),
                id="candidate-data-root",
                placeholder="Data root",
                compact=True,
            )
        yield SelectionList[str](id="candidate-targets")
        yield Static("Reading My recipes…", id="candidate-picker-note", markup=False)
        with Horizontal(id="candidate-picker-actions"):
            yield Button(
                "Select all in My recipes",
                id="candidate-select-library",
                compact=True,
                disabled=True,
            )
            yield Button(
                "Browse other recipes…", id="candidate-browse", compact=True, disabled=True
            )
            yield Button("Show archived", id="candidate-archived", compact=True)

    @property
    def selection(self) -> CandidateTestSelection:
        return CandidateTestSelection(
            tuple(sorted(self.query_one("#candidate-targets", SelectionList).selected)),
            self.query_one("#candidate-data-root", Input).value,
        )

    def on_mount(self) -> None:
        if self._autostart:
            self.start_observing()

    def start_observing(self) -> None:
        if not self._started:
            self._started = True
            self._load(include_catalog=False)

    @work(exclusive=True)
    async def _load(self, *, include_catalog: bool) -> None:
        browse = self.query_one("#candidate-browse", Button)
        info = self.query_one("#candidate-picker-note", Static)
        browse.disabled = True
        try:
            observe = observe_catalog if include_catalog else observe_library
            observation = await asyncio.to_thread(
                observe, self._recipes, self._prefix, canonical=True
            )
        except (OSError, ValueError, RuntimeError) as error:
            info.update(f"Cannot read test recipes: {error}")
            browse.disabled = False
            return
        choices = self.query_one("#candidate-targets", SelectionList)
        selected = set(choices.selected)
        membership = set(observation.membership or ())
        compatible = sorted(
            (
                name
                for name, entry in observation.entries.items()
                if entry.recipe is not None
                and entry.recipe.runtime.partition("/")[0] == self._family
            ),
            key=lambda name: (name not in membership, name),
        )
        self._member_ids = tuple(name for name in compatible if name in membership)
        self._archived_options.clear()
        choices.clear_options()
        for name in compatible:
            label = name if name in membership else f"{name} (one-off)"
            if observation.entries[name].archived:
                label = f"Archived · {label}"
                if name not in membership:
                    self._archived_options.append((label, name))
                    continue
            choices.add_option((label, name, name in selected))
        if include_catalog and self._archived_options:
            browse.display = False
            self.query_one("#candidate-archived", Button).display = True
        self.query_one("#candidate-select-library", Button).disabled = not self._member_ids
        info.update(
            "One-off targets do not change My recipes."
            if include_catalog and compatible
            else "No compatible recipes found."
            if include_catalog
            else f"{len(self._member_ids)} compatible in My recipes."
        )
        browse.disabled = include_catalog
        self.post_message(self.Changed())

    @on(Button.Pressed, "#candidate-browse")
    def _browse(self) -> None:
        self._load(include_catalog=True)

    @on(Button.Pressed, "#candidate-archived")
    def _show_archived(self) -> None:
        self.query_one("#candidate-archived", Button).disabled = True
        self.query_one("#candidate-targets", SelectionList).add_options(self._archived_options)

    @on(Button.Pressed, "#candidate-select-library")
    def _select_library(self) -> None:
        choices = self.query_one("#candidate-targets", SelectionList)
        for name in self._member_ids:
            choices.select(name)

    @on(SelectionList.SelectedChanged, "#candidate-targets")
    @on(Input.Changed, "#candidate-data-root")
    def _selection_changed(self) -> None:
        self.post_message(self.Changed())
