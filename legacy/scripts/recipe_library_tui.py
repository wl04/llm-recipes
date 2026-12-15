"""Browse the bundled catalog without preparing or changing recipe data."""

import asyncio
from pathlib import Path
from typing import ClassVar

from recipe_library import (
    LibraryObservation,
    observe_catalog,
    save_membership,
    suggest_membership,
)
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Select, SelectionList, Static
from textual.widgets.selection_list import Selection


class RecipeLibraryScreen(ModalScreen[bool]):
    """Edit an explicit selection; filters never modify hidden selections."""

    BINDINGS: ClassVar = [("escape", "dismiss(False)", "Back")]
    CSS = """
    RecipeLibraryScreen { align: center middle; }
    #catalog-panel { width: 96%; height: 94%; border: round $accent; padding: 0 1; }
    #catalog-panel Input, #catalog-panel Select { width: 1fr; }
    #catalog-choices { height: 1fr; }
    #catalog-status { height: auto; max-height: 3; }
    #catalog-panel Horizontal { height: auto; }
    #catalog-panel Button { min-width: 0; margin-right: 1; }
    """

    def __init__(self, recipes: Path, prefix: Path, data: Path) -> None:
        super().__init__()
        self.recipes = recipes
        self.prefix = prefix
        self.data = data
        self._catalog: LibraryObservation | None = None
        self._selection: set[str] = set()
        self._visible: set[str] = set()
        self._suggestions: tuple[str, ...] = ()
        self.cleanup_summary: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="catalog-panel"):
            yield Static("Add or remove recipes from My recipes")
            with Horizontal():
                yield Input(placeholder="Search recipes", id="catalog-search")
                yield Select[str]([], prompt="All engines", id="catalog-engine")
            yield Checkbox("Show archived", id="catalog-archived", compact=True)
            yield SelectionList[str](id="catalog-choices")
            yield Static("Reading local catalog…", id="catalog-status", markup=False)
            with Horizontal():
                yield Button("Save selection", id="catalog-save", compact=True, disabled=True)
                yield Button("Refresh catalog", id="catalog-refresh", compact=True)
                yield Button("Back", id="catalog-back", compact=True)
            with Horizontal():
                yield Button("Suggestions", id="catalog-suggest", compact=True, disabled=True)
                yield Button("Clean artifacts…", id="catalog-clean", compact=True, disabled=True)
                yield Button("Remove data…", id="catalog-remove", compact=True, disabled=True)

    def on_mount(self) -> None:
        self._load()

    @work(exclusive=True)
    async def _load(self) -> None:
        self.query_one("#catalog-save", Button).disabled = True
        try:
            catalog = await asyncio.to_thread(observe_catalog, self.recipes, self.prefix)
        except (OSError, ValueError, RuntimeError) as error:
            self._set_status(f"Cannot read catalog: {error}")
            return
        self._set_status("")
        if self._catalog is None or catalog.membership != self._catalog.membership:
            if self._catalog is not None:
                self._set_status("Membership changed. Review the current selection.")
            self._selection = set(catalog.membership or ())
            self._visible.clear()
        else:
            self._remember_choices()
        self._catalog = catalog
        engines = sorted(
            {entry.recipe.engine for entry in catalog.entries.values() if entry.recipe}
        )
        engine_filter = self.query_one("#catalog-engine", Select)
        engine_filter.set_options((engine, engine) for engine in engines)
        self._render_catalog()
        self._suggestions = ()
        if catalog.membership is None:
            self._suggestions = await asyncio.to_thread(
                suggest_membership, catalog.entries, catalog.entries, self.data
            )
        if self._suggestions:
            self._set_status("Suggestions use existing prepared data or verified selections.")
        self.query_one("#catalog-suggest", Button).disabled = not self._suggestions
        self.query_one("#catalog-save", Button).disabled = False

    def _set_status(self, text: str) -> None:
        self.query_one("#catalog-status", Static).update(text)

    def _remember_choices(self) -> None:
        choices = self.query_one("#catalog-choices", SelectionList)
        self._selection.difference_update(self._visible)
        self._selection.update(choices.selected)

    def _render_catalog(self) -> None:
        catalog = self._catalog
        if catalog is None:
            return
        choices = self.query_one("#catalog-choices", SelectionList)
        search = self.query_one("#catalog-search", Input).value.casefold()
        engine = self.query_one("#catalog-engine", Select).value
        show_archived = self.query_one("#catalog-archived", Checkbox).value
        choices.clear_options()
        self._visible.clear()
        for name, entry in catalog.entries.items():
            if entry.archived and not show_archived and name not in self._selection:
                continue
            matches_engine = engine is Select.NULL or (
                entry.recipe is not None and entry.recipe.engine == engine
            )
            if search not in name.casefold() or not matches_engine:
                continue
            label = name
            if entry.archived:
                label += " · Archived"
            if entry.recipe is None:
                label += f" · Unavailable: {entry.reason}"
            else:
                label += f" · {entry.recipe.engine}"
            choices.add_option(Selection(label, name, name in self._selection))
            self._visible.add(name)
        if choices.option_count and choices.highlighted is None:
            choices.highlighted = 0
        self._update_cleanup()

    @on(Input.Changed, "#catalog-search")
    @on(Checkbox.Changed, "#catalog-archived")
    @on(Select.Changed, "#catalog-engine")
    def _filter_changed(self) -> None:
        self._remember_choices()
        self._render_catalog()

    def _highlighted_name(self) -> str | None:
        choices = self.query_one("#catalog-choices", SelectionList)
        if choices.highlighted is None or choices.highlighted >= choices.option_count:
            return None
        return str(choices.get_option_at_index(choices.highlighted).value)

    @on(SelectionList.SelectionHighlighted, "#catalog-choices")
    def _update_cleanup(self) -> None:
        name = self._highlighted_name()
        entry = self._catalog.entries.get(name) if self._catalog and name is not None else None
        for button in ("#catalog-clean", "#catalog-remove"):
            self.query_one(button, Button).disabled = entry is None or entry.recipe is None

    @on(Button.Pressed)
    def _button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "catalog-back":
                self.dismiss(False)
            case "catalog-refresh":
                self._load()
            case "catalog-save":
                self._save()
            case "catalog-suggest":
                self._remember_choices()
                self._selection.update(self._suggestions)
                self._render_catalog()
            case "catalog-clean" | "catalog-remove":
                self._open_cleanup(clean=event.button.id == "catalog-clean")

    def _open_cleanup(self, *, clean: bool) -> None:
        from removal_tui import RemovalScreen

        name = self._highlighted_name()
        if self._catalog and name is not None:
            entry = self._catalog.entries[name]
            if entry.recipe is not None:
                self.app.push_screen(
                    RemovalScreen(entry.recipe, self.data, clean=clean), self._cleanup_closed
                )

    def _cleanup_closed(self, summary: str | None) -> None:
        if summary:
            self.cleanup_summary = summary
            self._set_status(summary)

    def _save(self) -> None:
        if self._catalog is None:
            return
        self._remember_choices()
        try:
            save_membership(self.prefix, self._selection, expected=self._catalog.membership)
        except (OSError, ValueError) as error:
            self._set_status(str(error))
        else:
            self.dismiss(True)
