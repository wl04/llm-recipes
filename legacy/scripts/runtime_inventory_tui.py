"""Browse installed releases and inspect one declared image on demand."""

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar

from build_runtime import inspect_pinned_image, plan_build
from launcher import Recipe
from pinned_runtime_tui import PinnedRuntimeReviewScreen
from runtime_inventory import (
    RuntimeFamily,
    RuntimeInventory,
    RuntimeInventoryEntry,
    observe_runtime_inventory,
)
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Select, Static


def _family_label(name: str) -> str:
    return {
        "comfyui": "ComfyUI",
        "strata": "Strata",
        "radiance": "Radiance",
        "exllamav3-tabbyapi": "TabbyAPI / EXL3",
    }.get(name, name)


def _version(entry: RuntimeInventoryEntry) -> str:
    if entry.variant == "default" or not entry.installed:
        return entry.runtime.image.rpartition(":")[2].partition("-")[0]
    return entry.variant.partition("-")[0]


def _usage(family: RuntimeFamily) -> str:
    used = family.in_use
    if len(used) == 1:
        return _version(used[0])
    return f"{len(used)} versions" if used else "Not in use"


def _image_status(entry: RuntimeInventoryEntry) -> str:
    if entry.job is not None:
        return "Building" if entry.job.state == "running" else "Recovery"
    return "Not checked" if entry.installed else "Local pin"


class RuntimeInventoryTable(DataTable[str]):
    def __init__(self) -> None:
        super().__init__(id="runtime-inventory", cursor_type="row", zebra_stripes=True)
        self.families: tuple[RuntimeFamily, ...] = ()
        self._targets: dict[str, RuntimeInventoryEntry] = {}

    def on_mount(self) -> None:
        self.add_column("Family", width=15)
        self.add_column("In use", width=12)
        self.add_column("My recipes", width=10)
        self.add_column("Target image", key="image", width=12)

    @property
    def family(self) -> RuntimeFamily | None:
        if self.cursor_row < len(self.families):
            return self.families[self.cursor_row]
        return None

    @property
    def selected(self) -> RuntimeInventoryEntry | None:
        family = self.family
        if family is None:
            return None
        return self._targets.get(family.name) or family.baseline

    def populate(self, inventory: RuntimeInventory) -> None:
        previous = self.family
        self.families = ()
        self.clear()
        families = inventory.families
        targets = {}
        row = 0
        for index, family in enumerate(families):
            name = family.name
            if previous and previous.name == name:
                row = index
            prior = self._targets.get(name)
            if prior is not None:
                for current in family.versions:
                    if current.runtime == prior.runtime and current.installed:
                        targets[name] = current
                        break
            target = targets.get(name) or family.baseline
            self.add_row(
                _family_label(name),
                _usage(family),
                str(sum(len(entry.selections) for entry in family.versions)),
                _image_status(target),
                key=name,
            )
        self.move_cursor(row=row)
        self._targets = targets
        self.families = families

    def select_target(self, entry: RuntimeInventoryEntry) -> None:
        name = entry.runtime.family
        if entry != self.selected:
            self.update_cell(name, "image", _image_status(entry))
        self._targets[name] = entry

    def inspected(self, entry: RuntimeInventoryEntry, status: str) -> None:
        if entry == self.selected and entry.job is None:
            self.update_cell(entry.runtime.family, "image", status)


class RuntimeInventoryScreen(ModalScreen[RuntimeInventoryEntry | str | None]):
    BINDINGS: ClassVar = [("escape", "dismiss()", "Back")]
    CSS = """
    RuntimeInventoryScreen { align: center middle; }
    #runtime-inventory-dialog { width: 96%; height: 92%; border: round $accent; padding: 0 1; }
    #runtime-inventory-details { height: 1fr; }
    #runtime-inventory-actions, #runtime-version-actions { height: 1; }
    #runtime-inventory-dialog Button { min-width: 0; margin-right: 1; }
    """

    def __init__(
        self,
        application: Path,
        members: Sequence[Recipe],
        *,
        prefix: Path | None = None,
        entry: RuntimeInventoryEntry | None = None,
        versions: tuple[RuntimeInventoryEntry, ...] = (),
        inspected: Callable[[RuntimeInventoryEntry, str], None] | None = None,
    ) -> None:
        super().__init__()
        self._application = application
        self._prefix = prefix or application.parent
        self._members = members
        self._entry = entry
        self._versions = versions
        self._inspected = inspected
        self._entries: tuple[RuntimeInventoryEntry, ...] = ()
        self._revision = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-inventory-dialog"):
            title = _family_label(self._entry.runtime.family) if self._entry else "Runtime"
            yield Static(f"{title} versions")
            yield Select[int]([], id="runtime-inventory-release", compact=True)
            with VerticalScroll(id="runtime-inventory-details"):
                yield Static("Reading releases…", id="runtime-inventory-text", markup=False)
                yield Static("", id="runtime-inventory-warnings", markup=False)
            with Horizontal(id="runtime-inventory-actions"):
                yield Button(
                    "Inspect image", id="runtime-inventory-inspect", compact=True, disabled=True
                )
                yield Button(
                    "Prepare pinned…", id="runtime-inventory-prepare", compact=True, disabled=True
                )
                yield Button(
                    "Check runtime…", id="runtime-inventory-check", compact=True, disabled=True
                )
            with Horizontal(id="runtime-version-actions"):
                if self._versions:
                    yield Button("Set target", id="runtime-inventory-target", compact=True)
                    yield Button("View job", id="runtime-version-job", compact=True)
                yield Button("Back", id="runtime-inventory-back", compact=True)

    def on_mount(self) -> None:
        self._load()

    @work
    async def _load(self) -> None:
        observation = (
            RuntimeInventory(self._versions or (self._entry,), ())
            if self._entry is not None
            else await asyncio.to_thread(
                observe_runtime_inventory, self._application, self._members
            )
        )
        self._entries = observation.entries
        warnings = self.query_one("#runtime-inventory-warnings", Static)
        warnings.update("\n".join(observation.warnings))
        choices = self.query_one("#runtime-inventory-release", Select)
        choices.display = len(self._entries) > 1
        choices.set_options(
            (_version_option(entry), index) for index, entry in enumerate(self._entries)
        )
        if self._entries:
            choices.value = self._entries.index(self._entry) if self._entry else 0
        else:
            text = self.query_one("#runtime-inventory-text", Static)
            text.update("No release descriptors found.")

    @on(Select.Changed, "#runtime-inventory-release")
    def _select_release(self, event: Select.Changed) -> None:
        if event.value != event.select.value or not isinstance(event.value, int):
            return
        self._revision += 1
        entry = self._entries[event.value]
        self._display(entry, _image_status(entry))
        if self._versions:
            self.query_one("#runtime-inventory-target", Button).disabled = not entry.installed
            self.query_one("#runtime-version-job", Button).display = entry.job is not None
        for action in ("inspect", "prepare", "check"):
            button = self.query_one(f"#runtime-inventory-{action}", Button)
            button.disabled = not self._entries[event.value].installed or (
                action != "inspect" and self._application != self._prefix / "app"
            )

    def _display(self, entry: RuntimeInventoryEntry, status: str) -> None:
        runtime = entry.runtime
        lines = [
            f"Release: {_release_label(entry)}",
            f"Locator: {runtime.locator}",
            f"Stack: {runtime.adapter} / {runtime.engine}",
            f"Source: {runtime.source}",
            f"Pins: {runtime.pins}",
            f"Declared image: {runtime.image}",
            f"Local image: {status}",
        ]
        lines.extend(f"{recipe}: {image}" for recipe, image in entry.selections)
        if not entry.installed:
            lines.append("Pin is not installed. Open its build in Jobs to inspect the candidate.")
        elif self._application != self._prefix / "app":
            lines.append("Prepare and check require an installed snapshot.")
        self.query_one("#runtime-inventory-text", Static).update("\n".join(lines))

    @on(Button.Pressed, "#runtime-inventory-target, #runtime-version-job")
    def _choose(self, event: Button.Pressed) -> None:
        index = self.query_one("#runtime-inventory-release", Select).value
        if not isinstance(index, int):
            return
        entry = self._entries[index]
        if event.button.id == "runtime-version-job":
            if entry.job is not None:
                self.dismiss(entry.job.identifier)
        elif entry.installed:
            self.dismiss(entry)

    @on(Button.Pressed, "#runtime-inventory-back")
    def _back(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#runtime-inventory-prepare, #runtime-inventory-check")
    def _review_runtime(self, event: Button.Pressed) -> None:
        index = self.query_one("#runtime-inventory-release", Select).value
        if isinstance(index, int) and self._entries[index].installed:
            locator = self._entries[index].runtime.locator
            self.app.push_screen(
                PinnedRuntimeReviewScreen(
                    self._prefix,
                    locator,
                    check_only=event.button.id == "runtime-inventory-check",
                ),
                self._review_closed,
            )

    def _review_closed(self, identifier: str | None) -> None:
        if identifier is not None:
            self.dismiss(identifier)

    @on(Button.Pressed, "#runtime-inventory-inspect")
    def _inspect(self) -> None:
        index = self.query_one("#runtime-inventory-release", Select).value
        if isinstance(index, int) and self._entries[index].installed:
            self._revision += 1
            self._display(self._entries[index], "Inspecting…")
            self._inspect_image(index, self._revision)

    @work(exclusive=True, group="runtime-inventory-image")
    async def _inspect_image(self, index: int, revision: int) -> None:
        entry = self._entries[index]
        try:
            plan = await asyncio.to_thread(plan_build, entry.runtime.source, entry.runtime.pins)
            if plan.image != entry.runtime.image:
                raise ValueError("The declared tag changed. Reopen Runtimes.")
            decision = await asyncio.to_thread(inspect_pinned_image, plan)
            label = (
                "Unavailable"
                if decision.status == "inspection-unavailable"
                else decision.status.capitalize()
            )
            status = f"{decision.status} · {decision.detail}"
            if decision.image_id is not None:
                status += f"\nImage ID: {decision.image_id}"
        except (OSError, ValueError, RuntimeError) as error:
            label = "Unavailable"
            status = f"Inspection unavailable: {error}"
        if revision == self._revision:
            self._display(entry, status)
            if self._inspected is not None:
                self._inspected(entry, label)


def _version_option(entry: RuntimeInventoryEntry) -> str:
    label = entry.variant
    if label == "default":
        label = f"Family base · {_version(entry)}"
    if entry.selections:
        label = f"In use ({len(entry.selections)}) · {label}"
    if entry.job:
        label = f"{_image_status(entry)} · {label}"
    return label


def _release_label(entry: RuntimeInventoryEntry) -> str:
    runtime = entry.runtime
    if runtime.locator == runtime.family:
        return f"{runtime.family} (family base)"
    return runtime.locator
