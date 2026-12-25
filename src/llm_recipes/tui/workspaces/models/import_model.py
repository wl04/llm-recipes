"""Discover, review and explicitly admit a local model import on one screen."""

import asyncio
import shlex
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from os.path import commonpath
from pathlib import Path

from rich.segment import Segment
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Key
from textual.geometry import Size
from textual.timer import Timer
from textual.widgets import Button, Input, Select, Static

from llm_recipes.application.contracts import Job, JobState, Receipt, Snapshot
from llm_recipes.application.jobs.recovery import (
    Attempt,
    Intent,
    Recovery,
    RecoveryResult,
    RecoveryState,
)
from llm_recipes.application.models.importing import IMPORT, REGISTER, TRANSFER, import_request
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.naming import Discovery, display_name
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.workspace import ImportedVariant, completed_import
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.components.bar import ActionButton, PointerButton
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import Dialog, Result
from llm_recipes.tui.navigation.registry import Action, lookup, owned
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.submission import (
    REFUSALS,
    StaleSubmission,
    Submission,
    acknowledge,
    submission_identity,
)
from llm_recipes.tui.workspaces.jobs.browser import cleared_receipt_text
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, eligible
from llm_recipes.tui.workspaces.jobs.detail import (
    job_decision,
    open_receipted_job,
    return_to_inspection,
    unrecorded_cancellation,
)
from llm_recipes.tui.workspaces.jobs.presentation import (
    STATUS,
    elapsed_clock,
    progress_label,
    receipt_text,
)

VIEW = "import_gguf"
TRANSFER_ACTIONS = tuple(item for item in owned(VIEW) if item.context == "import mode")
DEBOUNCE_SECONDS = 0.25
POLL_SECONDS = 0.5
PATH_PANEL_MAX_WIDTH = 94
CHECK_SUBMISSION = "Check the original submission. Checking cannot create another Job."
BACK_LEAVES_IMPORT = "Back does not cancel the import."
REVIEW_LINE_CELLS = 76
PREVIEW_LINE_CELLS = 68
REVIEW_NEEDS_ROOM = "Enlarge the terminal to see the full review before approving."


@dataclass(slots=True)
class ImportSubmission(Submission):
    outcome: Receipt | Review | Problem | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportChoice(Result):
    imported: ImportedVariant


@dataclass(frozen=True, slots=True)
class ModePreviews:
    reviews: tuple[Review | Problem, ...]
    space: tuple[str, int] | None


def _paths(text: str) -> tuple[Path, ...]:
    try:
        parts = shlex.split(text)
    except ValueError as error:
        raise Problem(Reason.INVALID, "Finish quoting paths that contain spaces") from error
    paths = tuple(Path(part) for part in parts)
    if not paths or any(
        not part.isprintable() or not path.is_absolute()
        for part, path in zip(parts, paths, strict=True)
    ):
        raise Problem(
            Reason.INVALID, "Enter absolute paths, quoting each path that contains spaces"
        )
    return paths


def _discover(models: Models, paths: tuple[Path, ...]) -> Discovery:
    try:
        return models.discover_import(paths)
    except OSError as error:
        raise Problem(Reason.UNAVAILABLE, "Cannot read the local model paths") from error


def _effects(mode: str, review: Review) -> str:
    count = sum(step.kind == TRANSFER for step in review.steps)
    size = dict(review.facts)["bytes_to_copy"]
    paths = "path" if count == 1 else "paths"
    effect = {
        "move": f"Move removes {count} original {paths}; {size} B copied.",
        "copy": f"Copy: {size} B; originals stay; library files are independent.",
        "symlink": f"Symlink: {size} B copied; keep the original targets available.",
        "hard-link": f"Hard link: {size} B copied; original paths stay; file contents are shared.",
    }
    return effect[mode]


def _review_line(line: str, cells: int = REVIEW_LINE_CELLS) -> str:
    text = Text(plain(line))
    text.truncate(cells, overflow="ellipsis")
    return text.plain


def _path_fact(label: str, locator: str) -> str:
    segment = Segment(plain(locator))
    budget = PREVIEW_LINE_CELLS - Text(label).cell_len
    if segment.cell_length <= budget:
        return label + segment.text
    head_cells = (budget - 3) // 3
    tail_cells = budget - 3 - head_cells
    head, _ = segment.split_cells(head_cells)
    _, tail = segment.split_cells(segment.cell_length - tail_cells)
    return f"{label}{head.text.rstrip()} … {tail.text.lstrip()}"


def _exact_review_value(value: object) -> str:
    # Word wrapping can discard spaces at the end of a painted row.
    return plain(value).replace("\\", r"\\").replace("␠", r"\␠").replace(" ", "␠")


def _move_sources(review: Review) -> tuple[str, ...]:
    sources = tuple(
        Path(str(dict(step.inputs)["source"])) for step in review.steps if step.kind == TRANSFER
    )
    parents = {source.parent for source in sources}
    root = Path(commonpath(parents))
    return (
        f"Source directories: {len(parents)}",
        f"Remove from {_exact_review_value(root)}:",
        *(f"  {_exact_review_value(source.relative_to(root))}" for source in sources),
    )


def _mapping(step: Step, sizes: dict[str, int]) -> str:
    inputs = dict(step.inputs)
    if step.kind == REGISTER:
        return plain(f"Register model: {inputs['name']}")
    text = f"{inputs['source']} → {step.target} ({sizes[Path(step.target).name]} B)"
    if blob := inputs.get("blob"):
        text += f"\nPinned cache blob: {blob}"
    return plain(text)


class ImportModel(Inspection[Discovery]):
    BINDINGS = bindings(VIEW)
    AUTO_FOCUS = "#import-gguf-paths"
    DEFAULT_CSS = """
    ImportModel .import-form {
        width: 100%; height: 100%; background: $background;
    }
    ImportModel .import-inputs { height: auto; }
    ImportModel VerticalScroll { height: 1fr; }
    ImportModel .path-entry-only { display: none; }
    ImportModel.-path-entry .path-entry-only { display: block; }
    ImportModel.-path-entry .import-inputs { background: $panel; padding-top: 1; }
    ImportModel.-path-entry .path-caption { padding: 0 2; text-style: bold; color: $secondary; }
    ImportModel.-path-entry .path-guidance { height: auto; padding: 0 2; margin: 0 0 1 0; }
    ImportModel.-path-entry .path-readout, ImportModel.-path-entry .import-feedback {
        height: auto; padding: 0 2; background: $panel;
    }
    ImportModel.-path-entry #import-gguf-paths {
        height: 1; border: none; padding: 0 2; background: $launcher-bar;
    }
    ImportModel.-path-entry #import-gguf-paths:focus {
        background: $primary; background-tint: transparent;
        color: $launcher-on-focus; text-style: bold;
    }
    ImportModel.-path-entry #import-gguf-paths:focus > .input--placeholder {
        color: $launcher-on-focus;
    }
    ImportModel.-path-entry #import-gguf-paths:focus > .input--selection {
        background: $launcher-on-focus; color: $primary;
    }
    ImportModel.-path-entry #import-gguf-paths:nocolor:focus { text-style: reverse bold; }
    ImportModel.-selection .path-entry-only { display: block; }
    ImportModel.-selection .import-inputs { height: auto; background: $panel; }
    ImportModel.-selection .path-caption, ImportModel.-selection .path-guidance { display: none; }
    ImportModel .import-fields { height: auto; }
    ImportModel.-selection.-import-wide .import-fields { layout: horizontal; }
    ImportModel.-selection.-import-wide .import-fields > * { width: 1fr; }
    ImportModel.-selection .import-feedback, ImportModel.-selection .path-readout {
        height: auto; padding: 0 2; background: $panel;
    }
    ImportModel .operation-panels { height: auto; }
    ImportModel.-operation .operation-panels { margin-top: 1; }
    ImportModel.-operation .import-feedback, ImportModel .operation-details {
        height: auto; padding: 1 2; background: $panel;
    }
    ImportModel .operation-details { margin-top: 1; }
    ImportModel.-transfer-review .operation-panels { margin-top: 0; }
    ImportModel.-transfer-review .import-feedback, ImportModel.-transfer-review .operation-details {
        padding: 0 2;
    }
    ImportModel.-operation.-import-wide .operation-panels { layout: horizontal; }
    ImportModel.-operation.-import-wide .operation-panels > * { width: 1fr; }
    ImportModel.-operation.-import-wide .operation-details { margin: 0 0 0 1; }
    ImportModel.-operation-warning ScreenHeading .badge { color: $warning; }
    ImportModel.-operation-active ScreenHeading .badge { color: $launcher-key; }
    ImportModel.-operation-good ScreenHeading .badge { color: $success; }
    ImportModel .method-comparison { height: auto; margin: 1 0; }
    ImportModel .method-list { width: 2fr; height: auto; background: $panel; }
    ImportModel .method-list > Static {
        height: 1; padding: 0 2; color: $secondary; text-style: bold;
    }
    ImportModel .method-preview {
        width: 3fr; height: auto; margin-left: 1; padding: 0 2; background: $panel;
    }
    """
    CSS = """
    ImportModel .method-list ActionButton {
        width: 100%; height: 1; min-height: 1; padding: 0 2; content-align: left middle;
        text-align: left;
        background: $panel; color: $foreground; tint: transparent;
    }
    ImportModel .method-list ActionButton.-selected { background: $launcher-selected; }
    ImportModel .method-list ActionButton:disabled { color: $text-muted; }
    ImportModel .method-list ActionButton:focus { background: $primary; color: $launcher-on-focus; }
    ImportModel:nocolor .method-list ActionButton:focus { text-style: reverse bold; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        models: Models,
        snapshot: Snapshot,
        *,
        available_bytes: Callable[[Path], int] | None = None,
        model_details: Callable[[ImportedVariant], Dialog] | None = None,
        inspect_models: Callable[[Receipt, bool, Callable[[Problem | None], None]], None]
        | None = None,
        for_profile: bool = False,
    ) -> None:
        super().__init__(VIEW, reads, snapshot.offline, self.discover, self.show_discovery)
        self.add_class("-path-entry")
        self.commands = commands
        self.models = models
        self.snapshot = snapshot
        self.available_bytes = available_bytes
        self.model_details = model_details
        self.inspect_models = inspect_models
        self.for_profile = for_profile
        self.profile_submission = ""
        self.imported: ImportedVariant | None = None
        self.path = Input(
            placeholder="/model-folder or '/path with spaces/model-file'", id="import-gguf-paths"
        )
        self.choice = Select[str](
            [], prompt="Choose one complete variant", id="import-gguf-variant"
        )
        self.choice.display = False
        self.display_name = Input(placeholder="Display name", id="import-model-name")
        self.display_name.border_title = "Display name (Esc ends edit)"
        self.display_name.display = False
        self.recheck = PointerButton("Recheck source", id="import-recheck-source", flat=True)
        self.recheck.display = False
        self.selected_source = ""
        self.method_return: tuple[str, ActionButton] | None = None
        self.inputs = Vertical(
            Static(
                "Local paths · one folder or a complete file set",
                classes="path-entry-only path-caption",
            ),
            Static(
                "Enter absolute paths. Quote paths with spaces.",
                classes="path-entry-only path-guidance",
            ),
            self.path,
            self.recheck,
            Vertical(self.choice, self.display_name, classes="import-fields"),
            classes="import-inputs",
        )
        self.workspace_strip = WorkspaceStrip("Models")
        self.path_heading = ScreenHeading()
        self.transfer_target = "Import a model"
        self.path_heading.show_target("Import a model", "Local files")
        self.body.add_class("import-feedback")
        self.path_readout = Static(classes="path-entry-only path-readout")
        self.method_buttons = tuple(
            button for button in self.bar.buttons if button.item.context == "import mode"
        )
        self.bar.buttons = tuple(
            button for button in self.bar.buttons if button not in self.method_buttons
        )
        self.bar.row = Horizontal(*self.bar.buttons)
        for button in self.method_buttons:
            button.styles.width = "100%"
            button.disabled = True
        self.method_preview = Static(classes="method-preview")
        self.comparison = Horizontal(
            Vertical(
                Static("Transfer methods"),
                *self.method_buttons,
                id="import-methods",
                classes="method-list",
            ),
            self.method_preview,
            classes="method-comparison",
        )
        self.comparison.display = False
        self.operation_details = Static(classes="operation-details")
        self.operation_details.display = False
        panels = Vertical(self.body, self.operation_details, classes="operation-panels")
        self.viewport = VerticalScroll(panels, self.comparison, self.path_readout)
        self.debounce: Timer | None = None
        self.job_poll: Timer | None = None
        # Do not allow a new draft to bypass an unanswered submission on this store.
        self.intent: Intent = (snapshot.store, IMPORT, VIEW)
        self.saved_attempt: Attempt | None = None
        self.absent_attempt: Attempt | None = None
        self.receipt_attempt: Attempt | None = None
        self.journal_checked = commands.recovery is None
        self.path.disabled = not self.journal_checked
        self.receipt: Receipt | None = None
        self.cancel_notice = ""
        self.terminal = False
        self.result: Discovery | None = None
        self.path_text = ""
        self.paths: tuple[Path, ...] = ()
        self.keys: tuple[str, ...] = ()
        self.variant_lost = False
        self.name_variant = ""
        self.mode = ""
        self.decision: Review | None = None
        self.measured_review_size: Size | None = None
        self.previews: ModePreviews | None = None
        self.reviewed: dict[str, Review] = {}
        self.reviewed_input: tuple[tuple[Path, ...], str, str] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="import-form"):
            yield self.workspace_strip
            yield self.path_heading
            yield self.inputs
            yield self.viewport
            yield self.bar

    def on_mount(self) -> None:
        self.watch(self.viewport, "virtual_size", self.review_layout_changed, init=False)
        super().on_mount()

    def review_layout_changed(self) -> None:
        if self.active and "details" in self.context.actions:
            self.call_after_refresh(self.measure_review, self.app.size, self.decision)

    def present_bar(self) -> None:
        path_entry = self.has_class("-path-entry")
        reviewing = "details" in self.context.actions
        tracking = not path_entry and bool(
            self.receipt or self.saved_attempt or self.intent in self.commands.unanswered
        )
        operation = reviewing or tracking
        self.inputs.display = not operation
        comparing = "choose_mode" in self.context.actions
        selecting = (
            self.inputs.display
            and not self.path.disabled
            and (self.variant_lost or self.choice.display or self.result is not None)
        )
        self.set_class(selecting, "-selection")
        self.comparison.display = comparing
        if comparing:
            self.update_method_rows()
        else:
            for button in self.method_buttons:
                button.disabled = True
        self.recheck.display = selecting and self.variant_lost
        columns = self.app.size.width
        self.set_class(columns >= 120, "-import-wide")
        self.set_class(operation, "-operation")
        self.set_class(reviewing, "-transfer-review")
        self.set_class(operation and self.tone in ("warning", "failed"), "-operation-warning")
        self.set_class(operation and self.tone == "active", "-operation-active")
        self.set_class(operation and self.tone == "success", "-operation-good")
        if not operation:
            self.operation_details.display = False
        if operation or not (path_entry or selecting):
            state = self.message.partition(" / ")[0]
            target = self.transfer_target if operation else "Import a model"
            target_cells = (columns - 2 * frame_margin(columns)) // 2
            self.path_heading.show_target(_review_line(target, target_cells), state)
        self.path_readout.display = path_entry or comparing
        margin = frame_margin(columns)
        if path_entry:
            margin = max(margin, (columns - PATH_PANEL_MAX_WIDTH + 1) // 2)
        self.path_heading.align_below_strip(columns)
        self.inputs.styles.margin = (1, margin, 0, margin)
        self.viewport.styles.margin = (0, margin)
        self.bar.add_class("-frame")
        focus_check = "check" in self.context.actions and "check" not in self.bar.context.actions
        context = replace(self.context, inline_actions=tuple(item.id for item in TRANSFER_ACTIONS))
        message, tone = self.message, self.tone
        if reviewing and not self.review_is_visible():
            context = replace(
                context,
                actions=tuple(
                    action for action in context.actions if not action.startswith("approve_")
                ),
            )
            if self.measured_review_size != self.app.size:
                message = "Checking review layout…"
                self.call_after_refresh(self.measure_review, self.app.size, self.decision)
            else:
                message, tone = REVIEW_NEEDS_ROOM, "warning"
        self.bar.present(context, ("Offline / " if self.offline else "") + message, tone)
        if focus_check and self.active:
            check = self.query_one("#import_gguf-check", ActionButton)
            if check.display and not check.disabled:
                self.set_focus(check, scroll_visible=False)

    def review_is_visible(self) -> bool:
        return (
            self.measured_review_size == self.app.size
            and self.viewport.max_scroll_y == 0
            and self.viewport.max_scroll_x == 0
        )

    def measure_review(self, size: Size, review: Review | None) -> None:
        if self.active and self.app.size == size and self.decision is review:
            self.measured_review_size = size
            self.present_bar()
            self.refresh_bindings()

    def present_transfer(
        self,
        lines: tuple[str, ...],
        message: str,
        tone: str,
        *,
        review: Review | None = None,
        details: tuple[str, ...] = (),
        actions: tuple[str, ...] = (),
    ) -> None:
        self.remove_class("-path-entry")
        self.measured_review_size = None
        name = dict(review.facts).get("model") if review else None
        self.transfer_target = f"Import {plain(name)}" if name else "Import a model"
        self.operation_details.display = bool(details)
        if details:
            heading = Text(details[0], style="bold")
            self.operation_details.update(heading.append("\n" + "\n".join(details[1:]), "not bold"))
        self.present("\n".join(lines), message, tone, actions=actions)

    def update_method_rows(self) -> None:
        for button in self.method_buttons:
            selected = button.item.command == self.mode
            blocked = button.item.command not in self.reviewed
            suffix = " · Unavailable" if blocked else " · Selected" if selected else ""
            button.display = True
            button.disabled = blocked
            button.label = Text(button.item.label + suffix)
            button.set_class(selected and not blocked, "-selected")
        self.show_method_preview()

    def show_method_preview(self) -> None:
        focused = self.focused
        item: Action | None
        if focused in self.method_buttons and isinstance(focused, ActionButton):
            item = focused.item
        else:
            item = next(
                (action for action in TRANSFER_ACTIONS if action.command == self.mode), None
            )
        review = self.reviewed.get(item.command) if item else None
        if item and review:
            lines = [f"{item.label} preview", _effects(item.command, review)]
        elif self.reviewed:
            lines = [
                "Focus a method to preview its effects.",
                "Enter or click selects it without importing.",
            ]
        else:
            lines = ["No transfer method available"]
        reasons = dict(self.context.disabled_reasons)
        lines.extend(
            f"{item.label} unavailable: {reasons[item.id]}"
            for item in TRANSFER_ACTIONS
            if item.id in reasons
        )
        self.method_preview.update(Text("\n".join(lines)))

    def on_descendant_focus(self) -> None:
        if self.active and "choose_mode" in self.context.actions:
            self.show_method_preview()

    def on_key(self, event: Key) -> None:
        if not self.active or "choose_mode" not in self.context.actions:
            return
        enabled = tuple(button for button in self.method_buttons if not button.disabled)
        focused = self.focused
        if not isinstance(focused, ActionButton) or focused not in enabled:
            return
        index = enabled.index(focused)
        match event.key:
            case "up":
                index = max(0, index - 1)
            case "down":
                index = min(len(enabled) - 1, index + 1)
            case "home":
                index = 0
            case "end":
                index = len(enabled) - 1
            case _:
                return
        event.stop()
        event.prevent_default()
        self.set_focus(enabled[index])

    def remember_method_focus(self) -> None:
        focused = self.focused
        if isinstance(focused, ActionButton) and focused in self.method_buttons and self.selected:
            self.method_return = (self.selected, focused)

    def on_screen_suspend(self) -> None:
        self.remember_method_focus()
        super().on_screen_suspend()
        for button in (*self.method_buttons, self.recheck):
            button.pointer_press.cancel()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self.recheck:
            event.stop()
            if self.recheck.display and self.variant_lost:
                self.dispatch(lookup(f"{VIEW}.refresh"))

    def action_back(self) -> None:
        if self.active and self.focused is self.display_name:
            self.set_focus(self.bar.buttons[0], scroll_visible=False)
        else:
            super().action_back()

    def discover(self) -> Discovery:
        return _discover(self.models, self.paths)

    @property
    def selected(self) -> str:
        selected = self.choice.value
        return selected if isinstance(selected, str) and selected in self.keys else ""

    def review_input(self) -> tuple[tuple[Path, ...], str, str]:
        key = self.selected
        return self.paths, key, self.display_name.value if key == self.name_variant else ""

    def bind_name(self, key: str) -> None:
        if key != self.name_variant:
            self.mode = ""
            self.decision = None
            with self.prevent(Input.Changed):
                self.display_name.value = ""
            self.name_variant = key

    def source_lines(self) -> tuple[str, ...]:
        return ("Source paths:", *(plain(path) for path in self.paths))

    def set_paths(self, paths: tuple[Path, ...]) -> None:
        """Set a folder or explicit file set without going through the text input."""
        if not self.active or self.path.disabled:
            return
        self.path_text = ""
        with self.prevent(Input.Changed):
            self.path.value = ""
        self.update_paths(paths)
        self.reload()

    def update_paths(self, paths: tuple[Path, ...]) -> None:
        if paths != self.paths:
            self.paths = paths
            self.invalidate(reset_source=True)
            self.bind_name("")

    def on_input_changed(self, event: Input.Changed) -> None:
        if not self.active or event.input.disabled or event.value != event.input.value:
            return
        if event.input is self.path and self.path.value != self.path_text:
            self.reload()
        elif event.input is self.display_name and self.result is not None:
            self.decision = None
            self.reads.stop()
            self.reviewed_input = None
            if self.debounce is not None:
                self.debounce.stop()
            self.present("Review the updated display name.", "Waiting to preview…")
            self.debounce = self.set_timer(DEBOUNCE_SECONDS, self.preview_modes)

    def on_input_submitted(self) -> None:
        # Enter flushes pending inspection; it never approves an import.
        if self.debounce is not None:
            if self.result is None:
                self.inspect_paths()
            else:
                self.preview_modes()

    def on_select_changed(self, event: Select.Changed) -> None:
        if (
            event.select is self.choice
            and self.choice.display
            and self.active
            and self.result is not None
            and not self.path.disabled
            and event.value == self.choice.value
        ):
            if self.selected:
                self.variant_lost = False
            self.preview_modes()

    def present_paths(self, message: str, text: str = "", tone: str = "normal") -> None:
        if self.variant_lost or self.choice.display or self.display_name.display:
            self.present(text or "\n".join(self.source_lines()), message, tone)
            return
        self.add_class("-path-entry")
        self.path_heading.show_target("Import a model", "Local files")
        path_text = self.path_text or shlex.join(str(path) for path in self.paths)
        self.path_readout.update(Text(plain(path_text), overflow="fold"))
        self.present(text, message, tone)

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        self.remember_method_focus()
        self.remove_class("-path-entry")
        attempt = self.commands.unanswered.get(self.intent)
        if isinstance(attempt, ImportSubmission):
            self.show_admission(attempt)
        elif self.receipt:
            self.poll_job(manual=manual)
        elif (
            manual
            and (recovery := self.commands.recovery)
            and (saved := self.saved_attempt or self.absent_attempt)
        ):
            self.check_saved(recovery, saved)
        elif not self.journal_checked and (recovery := self.commands.recovery):
            self.lock_draft()
            if self.saved_attempt:
                self.show_saved()
                return
            self.present_paths("Checking submissions…", "Checking for an unanswered import.")
            self.reads.start(
                lambda: recovery.find(self.intent), self.receive_attempt, manual=manual
            )
        else:
            self.reads.stop()
            self.invalidate()
            if self.models.store != self.snapshot.store:
                self.present("Store changed. Return and refresh.", "Import unavailable", "failed")
                return
            # Reconcile text edits that arrived while this screen was covered.
            if self.path.value or self.path_text:
                if self.path_text != self.path.value:
                    self.viewport.scroll_to(y=0, animate=False)
                self.path_text = self.path.value
                try:
                    paths = _paths(self.path_text) if self.path_text.strip() else ()
                except Problem as error:
                    self.update_paths(())
                    self.present_paths("Check the paths", explain(error), "warning")
                    return
                self.update_paths(paths)
            if self.paths:
                self.present_paths("Waiting to inspect… Enter inspects now without importing.")
                self.debounce = self.set_timer(DEBOUNCE_SECONDS, self.inspect_paths)
            else:
                self.present_paths("Type paths, then press Enter to inspect. This does not import.")

    def receive_attempt(self, result: Attempt | Problem | None) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.present_paths("Cannot check submissions", explain(result), "warning")
        elif result:
            self.saved_attempt = result
            self.remove_class("-path-entry")
            self.show_saved()
        else:
            self.journal_checked = True
            self.path.disabled = self.choice.disabled = self.display_name.disabled = False
            self.set_focus(self.path)
            self.reload()

    def lock_draft(self) -> None:
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.invalidate()

    def check_saved(self, recovery: Recovery, saved: Attempt) -> None:
        self.saved_attempt = saved
        self.journal_checked = False
        self.lock_draft()
        self.present_transfer(
            (submission_identity(saved.store, saved.submission_id),),
            "Checking submission…",
            "active",
        )
        self.reads.start(lambda: recovery.check(saved), self.show_saved)

    def show_saved(self, result: RecoveryResult | Problem | None = None) -> None:
        if not self.active or (saved := self.saved_attempt) is None:
            return
        if isinstance(result, RecoveryResult):
            if result.state == RecoveryState.STALE:
                self.saved_attempt = self.absent_attempt = None
                self.journal_checked = False
                self.reload()
                return
            if result.state == RecoveryState.ABSENT:
                self.absent_attempt = saved
                self.saved_attempt = None
                self.receive_attempt(None)
                return
            if result.receipt:
                self.receipt_attempt = saved
                self.show_receipt(result.job.review if result.job else None, result.receipt)
                return
        status = result.state if isinstance(result, RecoveryResult) else "Submission unanswered"
        detail = explain(result) if isinstance(result, Problem) else CHECK_SUBMISSION
        self.present_transfer(
            (detail, submission_identity(saved.store, saved.submission_id)),
            status,
            "warning",
            actions=("check",),
        )

    def invalidate(self, *, reset_source: bool = False) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        self.previews = None
        self.reviewed.clear()
        self.reviewed_input = None
        self.result = None
        if reset_source:
            self.mode = ""
            self.decision = None
            self.keys = ()
            self.variant_lost = False
            self.selected_source = ""
            self.method_return = None
            with self.prevent(Select.Changed):
                self.choice.clear()
            self.choice.display = False
            self.display_name.display = False
            self.viewport.scroll_to(y=0, animate=False)

    def inspect_paths(self) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        if not self.active or self.path_text != self.path.value or self.path.disabled:
            return
        paths = self.paths
        self.present_paths("Inspecting local paths… Nothing is being imported.")
        self.reads.start(
            lambda: _discover(self.models, paths),
            lambda result: self.receive(result) if paths == self.paths else None,
        )

    def receive(self, result: Discovery | Problem) -> None:
        if (
            self.active
            and isinstance(result, Problem)
            and result.reason == Reason.MISSING
            and (self.selected or self.variant_lost)
        ):
            self.show_source_loss(result)
        else:
            super().receive(result)

    def show_source_loss(self, problem: Problem) -> None:
        source = self.selected_source
        self.invalidate(reset_source=True)
        self.selected_source = source
        self.variant_lost = True
        self.bind_name("")
        self.path_heading.show_target("Import a model", "Unavailable")
        self.present(
            "\n".join(
                (
                    "Selected variant is no longer available. Recheck the source.",
                    explain(problem),
                    *self.source_lines(),
                )
            ),
            "Source missing" if problem.reason == Reason.MISSING else "Variant unavailable",
            "warning",
        )
        self.set_focus(self.recheck, scroll_visible=False)

    def show_discovery(self, result: Discovery) -> None:
        self.remove_class("-path-entry")
        selected = self.selected
        keys = tuple(selection_key(variant) for variant in result.scan.variants)
        if len(keys) != len(set(keys)):
            self.invalidate()
            self.choice.display = self.display_name.display = False
            self.present("Select a narrower model source.", "Ambiguous variants", "warning")
            return
        if selected and selected not in keys:
            self.variant_lost = True
        if not keys or not selected:
            self.path_heading.show_target(
                "Import a model", "Unavailable" if self.variant_lost else "Choose variant"
            )
        if self.name_variant not in keys:
            self.bind_name("")
        if keys != self.keys:
            with self.prevent(Select.Changed):
                self.choice.set_options(
                    (
                        Text(
                            plain(
                                f"{name.variant.name} / {variant.files[0].name}"
                                f" · Files: {len(variant.files)}"
                            )
                        ),
                        key,
                    )
                    for name, variant, key in zip(
                        result.names, result.scan.variants, keys, strict=True
                    )
                )
                if selected in keys:
                    self.choice.value = selected
                elif len(keys) == 1 and not self.keys and not self.variant_lost:
                    self.choice.value = keys[0]
        self.keys = keys
        self.result = result
        self.choice.display = len(keys) > 1 or (bool(keys) and not self.selected)
        self.preview_modes()

    def preview_modes(self) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        result = self.result
        if (
            not self.active
            or self.path.disabled
            or result is None
            or self.path_text != self.path.value
        ):
            return
        self.reads.stop()
        self.previews = None
        self.reviewed.clear()
        self.reviewed_input = None
        if key := self.selected:
            self.bind_name(key)
        paths, key, name = inputs = self.review_input()
        self.display_name.display = bool(key)
        if not key:
            self.decision = None
            count = len(self.keys)
            lines = [f"{count} complete model variants"]
            if self.variant_lost:
                lines.insert(0, "Selected variant is no longer available. Choose a replacement.")
                if self.selected_source:
                    lines.insert(1, f"Unavailable: {self.selected_source}")
            lines.extend(f"Excluded: {plain(reason)}" for reason in result.scan.blockers)
            lines.extend(self.source_lines())
            self.present(
                "\n".join(lines),
                "Choose a variant" if count else "No complete model variant",
                "warning",
            )
            if self.variant_lost and self.recheck.display:
                self.set_focus(self.recheck, scroll_visible=False)
            return
        suggested = result.display_name((self.keys.index(key),))
        self.display_name.placeholder = suggested
        try:
            label = display_name(name) if name else suggested
        except Problem as error:
            self.present(explain(error), "Check the display name", "warning")
            return
        self.present(plain(f"Model: {label}"), "Checking transfer modes…")

        def read() -> ModePreviews:
            previews: list[Review | Problem] = []
            destinations: set[str] = set()
            for action in TRANSFER_ACTIONS:
                try:
                    request = import_request(
                        paths, action.command, selected=key, name=name, offline=self.offline
                    )
                    review = self.commands.operations.preview(request, self.snapshot)
                    facts = dict(review.facts)
                    if (
                        review.store,
                        review.operation,
                        review.target,
                        facts.get("mode"),
                    ) != (self.snapshot.store, IMPORT, request.target, action.command):
                        raise Problem(Reason.CHANGED, "Import preview scope changed")
                except Problem as error:
                    if error.reason in (Reason.MISSING, Reason.CHANGED):
                        raise
                    previews.append(error)
                except OSError:
                    previews.append(Problem(Reason.UNAVAILABLE, "Cannot preview transfer"))
                else:
                    if "variants" in facts:
                        raise Problem(
                            Reason.CHANGED, "The file set no longer confirms this variant"
                        )
                    previews.append(review)
                    if isinstance(destination := facts.get("destination"), str):
                        destinations.add(destination)
            space = None
            if self.available_bytes and len(destinations) == 1:
                (destination,) = destinations
                with suppress(Problem, OSError):
                    space = (destination, self.available_bytes(Path(destination)))
            return ModePreviews(tuple(previews), space)

        def apply(previews: ModePreviews | Problem) -> None:
            if (
                not self.active
                or inputs != self.review_input()
                or self.path_text != self.path.value
            ):
                return
            if isinstance(previews, Problem):
                if previews.reason in (Reason.MISSING, Reason.CHANGED):
                    self.show_source_loss(previews)
                else:
                    self.present(explain(previews), "Import unavailable", "failed")
                return
            self.previews = previews
            self.reviewed_input = inputs
            self.show_previews()

        self.reads.start(read, apply)

    def show_previews(self) -> None:
        result = self.result
        if result is None or self.reviewed_input != self.review_input() or not self.previews:
            return
        index = self.keys.index(self.selected)
        variant = result.scan.variants[index]
        self.selected_source = plain(variant.files[0].name)
        name = self.display_name.value
        label = display_name(name) if name else result.display_name((index,))
        quantization = ", ".join(variant.quantization) or "unknown quantization"
        unit = "shard" if variant.format == "gguf" else "file"
        unit += "s" if len(variant.files) != 1 else ""
        heading = _review_line(f"Model: {label}", PREVIEW_LINE_CELLS)
        scope = _review_line(
            f"{variant.format.upper()} · {len(variant.files)} {unit} · {quantization}",
            PREVIEW_LINE_CELLS,
        )
        self.reviewed.clear()
        blocked: list[tuple[str, str]] = []
        for action, review in zip(TRANSFER_ACTIONS, self.previews.reviews, strict=True):
            try:
                if isinstance(review, Problem):
                    raise review
                review.require(self.snapshot.store, review.digest)
                self.reviewed[action.command] = review
            except Problem as error:
                reason = explain(error)
                blocked.append((action.id, reason))

        selected = self.reviewed.get(self.mode)
        expired = bool(self.decision and (not selected or selected.digest != self.decision.digest))
        if expired:
            self.decision = None
        absent = self.absent_attempt
        changed = bool(selected and absent and selected.digest != absent.digest)
        if changed:
            self.decision = None
        exclusions = [f"Excluded: {plain(reason)}" for reason in result.scan.blockers]
        source = _path_fact("Source: ", self.selected_source)
        mode = next(
            (action.label for action in TRANSFER_ACTIONS if action.command == self.mode),
            "Choose a method",
        )
        transfer = f"Transfer: {mode}" + (" (unavailable)" if self.mode and not selected else "")
        method = self.mode.replace("-", "_")
        if selected and self.decision:
            facts = dict(selected.facts)
            destination = str(facts["destination"])
            name = _exact_review_value(facts["model"])
            space = self.previews.space
            free = (
                f"{space[1]} B available at last check"
                if space and space[0] == destination
                else "Available space unknown"
            )
            other_variants = len(self.keys) - 1
            exclusions_summary = (
                f"Excluded variants: {other_variants}. Non-model files stay untouched."
                if other_variants
                else "Files outside this selection stay untouched."
            )
            sources = (
                _move_sources(selected)
                if self.mode == "move"
                else (f"Source: {self.selected_source}",)
            )
            self.present_transfer(
                (
                    f"Register as: {name}",
                    _review_line(f"Scope: {len(variant.files)} {unit} / {quantization}"),
                    *sources,
                    f"Destination: model library / {plain(Path(destination).name)}",
                    "Register one model. No overwrite.",
                    exclusions_summary,
                ),
                f"Review {mode.lower()}",
                "warning" if self.mode == "move" else "normal",
                review=selected,
                details=(
                    "Transfer effects (␠ = space)"
                    if any("␠" in line for line in (name, *sources))
                    else "Transfer effects",
                    _effects(self.mode, selected),
                    free,
                    "No ownership claim for cleanup.",
                ),
                actions=(f"approve_{method}", "details"),
            )
            return

        actions = ("choose_mode", *self.reviewed)
        warning: tuple[str, ...] = ()
        if changed:
            status = "Import review changed"
            warning = ("Dismiss the absent attempt in Jobs, then refresh here.",)
        elif expired:
            status = "Import review changed / review again"
        elif selected:
            status = "Review the selected transfer"
        else:
            status = "Choose a transfer mode" if self.reviewed else "No transfer mode available"
        if selected and not changed:
            actions += (f"review_{method}",)
        self.path_heading.show_target("Import a model", "Choose method")
        evidence = (*exclusions, "Original paths:", *(plain(file.path) for file in variant.files))
        self.path_readout.update(Text("\n".join(evidence), overflow="fold"))
        self.present(
            "\n".join(
                (
                    heading,
                    scope,
                    transfer,
                    source,
                    *warning,
                )
            ),
            status,
            "warning" if changed or expired or not self.reviewed else "normal",
            actions=actions,
            disabled_reasons=tuple(blocked),
        )
        returning, self.method_return = self.method_return, None
        if returning and returning[0] == self.selected and self.focused is self.bar.buttons[0]:
            button = returning[1]
            if not button.disabled:
                self.set_focus(button)

    @property
    def controls_origin(self) -> ControlsOrigin:
        target = "Import a model"
        if self.result and self.selected:
            index = self.keys.index(self.selected)
            name = self.display_name.value
            label = self.result.display_name((index,))
            if name:
                with suppress(Problem):
                    label = display_name(name)
            variant = self.result.scan.variants[index]
            target = " · ".join((label, *variant.quantization))
        if "choose_mode" in self.context.actions:
            return ControlsOrigin(
                target,
                self.message,
                "Transfer methods",
                (
                    "Tab to a method and press Enter, or click it, to select it.",
                    "Up and Down preview another method without changing the selection.",
                    "Choose Review for the selected method to see its effects.",
                    "Only Approve starts the selected transfer.",
                ),
            )
        return ControlsOrigin(target, self.message, "Import tasks")

    def open_transfer_details(self) -> None:
        if self.result is None or self.decision is None:
            return
        index = self.keys.index(self.selected)
        variant = self.result.scan.variants[index]
        sizes = {file.name: file.size for file in variant.files}
        excluded = [
            f"Excluded variant: {plain(other.files[0].name)}"
            for variant_index, other in enumerate(self.result.scan.variants)
            if variant_index != index
        ]
        excluded.extend(f"Excluded: {plain(reason)}" for reason in self.result.scan.blockers)
        facts = dict(self.decision.facts)
        mode = next(action.label for action in TRANSFER_ACTIONS if action.command == self.mode)
        lines = [
            f"{mode} / exact source and destination",
            plain(f"Destination: {facts['destination']}"),
            "Read only. Back returns to the transfer review.",
            *(_mapping(step, sizes) for step in self.decision.steps),
            *excluded,
            plain(f"Architecture: {variant.architecture or 'unknown'}"),
            plain(f"Quantization: {', '.join(variant.quantization) or 'unknown'}"),
        ]

        def back(_: Result | None) -> None:
            if self.active:
                self.set_focus(self.bar.buttons[0], scroll_visible=False)
                self.reload()

        self.reads.stop()
        self.app.push_screen(Dialog("details", text="\n".join(lines)), back)

    def restore(self, result: Result | None) -> None:
        # Approval requires its visible, focused control, never a More selection.
        if self.path.value != self.path_text or (
            result and result.action.command.startswith("approve_")
        ):
            result = None
        super().restore(result)

    @property
    def exit_warning(self) -> str:
        if self.path.value and not self.receipt:
            return "The model import draft will be lost."
        return ""

    def dispatch(self, item: Action) -> None:
        if not self.active or item.availability(self.context) is not True:
            return
        if (
            item.context == "import mode"
            or item.command.startswith(("review_", "approve_"))
            or item.destination == "details"
        ):
            if (
                self.bar.layout_result.blocked
                or self.path.value != self.path_text
                or self.review_input() != self.reviewed_input
                or self.receipt
                or self.path.disabled
                or self.intent in self.commands.unanswered
            ):
                return
            method = self.mode.replace("-", "_")
            if item.context == "import mode":
                self.mode = item.command
                self.viewport.scroll_to(y=0, animate=False)
                self.show_previews()
            elif item.command == f"review_{method}" and (review := self.reviewed.get(self.mode)):
                self.decision = review
                self.viewport.scroll_to(y=0, animate=False)
                self.show_previews()
                self.set_focus(self.bar.buttons[0], scroll_visible=False)
            elif item.command == f"approve_{method}":
                self.approve()
            elif item.destination == "details":
                self.open_transfer_details()
        elif (
            item.command == "back" and self.decision and not self.receipt and not self.path.disabled
        ):
            self.decision = None
            self.show_previews()
        elif item.destination == "receipt_models":
            self.open_cleared_models()
        elif item.destination in ("editor", "artifacts"):
            self.open_imported(item)
        elif item.destination == "job" and (receipt := self.receipt) and receipt.detail_id:
            self.poll_job(open_detail=True)
        elif item.destination == "cancel":
            self.poll_job(cancellation=item)
        elif item.command == "check":
            if self.saved_attempt and (recovery := self.commands.recovery):
                self.check_saved(recovery, self.saved_attempt)
                return
            attempt = self.commands.unanswered.get(self.intent)
            if attempt and not attempt.sending and not self.reads.worker:
                self.reads.start(
                    lambda: self.commands.check_submission(attempt),
                    lambda result: self.checked(attempt, result),
                )
        else:
            if item.command == "back" and self.receipt:
                acknowledge(self.app, self.commands.recovery, self.receipt_attempt)
            super().dispatch(item)

    def approve(self) -> None:
        review = self.decision
        current = self.reviewed.get(self.mode)
        absent = self.absent_attempt
        if not review or not current or current.digest != review.digest:
            return
        if not self.review_is_visible():
            return
        if absent and absent.digest != review.digest:
            return
        self.reads.stop()
        submission = (
            ImportSubmission(review, id=absent.submission_id, sending=True, durable=absent)
            if absent
            else ImportSubmission(review, sending=True)
        )
        if self.for_profile and not absent:
            self.profile_submission = submission.id
        self.decision = None
        self.commands.unanswered[self.intent] = submission
        self.show_unknown(submission)
        self.app.run_worker(self.submit(submission), group="admissions")

    async def submit(self, attempt: ImportSubmission) -> None:
        try:
            result: Receipt | Review | Problem = await asyncio.to_thread(
                self.commands.submit, self.intent, attempt
            )
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        attempt.outcome = result
        screen = self.app.screen
        if isinstance(screen, ImportModel) and screen.intent == self.intent:
            screen.show_admission(attempt)

    def show_admission(self, attempt: ImportSubmission) -> None:
        if not self.active or self.commands.unanswered.get(self.intent) is not attempt:
            return
        result, attempt.outcome = attempt.outcome, None
        if result is None:
            self.show_unknown(attempt)
        elif isinstance(result, Review) or (
            isinstance(result, Problem) and result.reason in REFUSALS
        ):
            del self.commands.unanswered[self.intent]
            self.path.disabled = self.choice.disabled = self.display_name.disabled = False
            self.absent_attempt = None
            self.journal_checked = self.commands.recovery is None
            self.invalidate()
            if isinstance(result, Problem):
                detail = explain(result)
            elif result.blockers:
                detail = plain(result.blockers[0])
            else:
                detail = "The import preview changed."
            self.present(
                f"{detail}\nRefresh or edit the paths to inspect again.", "Not admitted", "warning"
            )
        else:
            self.checked(attempt, result)

    def show_unknown(self, attempt: Submission, error: str = "") -> None:
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        facts = dict(attempt.review.facts)
        guidance = (
            "Back does not cancel the request."
            if attempt.sending
            else f"Work may be active. Back does not cancel it.\n{CHECK_SUBMISSION}"
        )
        self.present_transfer(
            (
                guidance,
                *((error,) if error else ()),
                submission_identity(attempt.review.store, attempt.id),
                plain(f"Transfer: {facts.get('mode')} / {facts.get('destination')}"),
            ),
            "Submitting…" if attempt.sending else "Submission unknown",
            "active" if attempt.sending else "warning",
            review=attempt.review,
            actions=() if attempt.sending else ("check",),
        )

    def checked(self, attempt: Submission, result: Receipt | Problem | None) -> None:
        if not self.active or self.commands.unanswered.get(self.intent) is not attempt:
            return
        if isinstance(result, StaleSubmission):
            del self.commands.unanswered[self.intent]
            self.absent_attempt = None
            self.journal_checked = False
            self.reload()
        elif isinstance(result, Problem):
            self.show_unknown(attempt, explain(result))
        elif result is None:
            del self.commands.unanswered[self.intent]
            self.absent_attempt = attempt.durable
            self.receive_attempt(None)
        elif not attempt.matches(result):
            self.show_unknown(attempt, "Receipt identity changed")
        else:
            del self.commands.unanswered[self.intent]
            self.receipt_attempt = attempt.durable
            self.show_receipt(attempt.review, result)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        self.receipt = receipt
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        self.set_focus(self.bar.buttons[0], scroll_visible=False)
        if receipt.history_cleared:
            self.show_cleared(receipt)
            return
        destination = dict(review.facts).get("destination") if review else None
        self.present_transfer(
            (
                "The import was accepted. Checking Job progress.",
                BACK_LEAVES_IMPORT,
                receipt_text(receipt),
                *((f"Destination: {plain(destination)}",) if destination else ()),
            ),
            "Admitted",
            "active",
            review=review,
        )
        self.job_poll = self.set_interval(POLL_SECONDS, self.poll_job)
        self.poll_job()

    def open_imported(self, action: Action) -> None:
        receipt, expected = self.receipt, self.imported
        use = action.destination == "editor"
        if not receipt or not expected or self.reads.worker:
            return
        if use and receipt.submission_id != self.profile_submission:
            return
        focus = self.focused

        def read() -> ImportedVariant | Receipt:
            observed = self.commands.receipt_job(receipt)
            if isinstance(observed, Receipt):
                return observed
            try:
                verified = completed_import(self.models, observed, verify_files=True)
            except OSError as error:
                raise Problem(Reason.UNAVAILABLE, "Cannot verify the imported files") from error
            latest = self.commands.receipt_job(receipt)
            if isinstance(latest, Receipt):
                return latest
            if verified != completed_import(self.models, latest):
                raise Problem(Reason.CHANGED, "Model registration changed during verification")
            return verified

        def apply(result: ImportedVariant | Receipt | Problem) -> None:
            if not self.active or self.receipt != receipt or self.imported != expected:
                return
            if isinstance(result, Receipt):
                self.show_cleared(result)
            elif isinstance(result, Problem) or result != expected:
                self.imported = None
                detail = (
                    explain(result)
                    if isinstance(result, Problem)
                    else "Model registration changed. Refresh to recheck."
                )
                self.present_transfer(
                    (detail, receipt_text(receipt)),
                    "Imported variant unavailable",
                    "warning",
                    actions=("job",),
                )
            elif use:
                acknowledge(self.app, self.commands.recovery, self.receipt_attempt)
                self.dismiss(ImportChoice(action, imported=result))
            elif self.model_details:
                self.app.push_screen(
                    self.model_details(result), lambda _: return_to_inspection(self, focus)
                )

        self.reads.start(read, apply)

    def poll_job(
        self, *, manual: bool = False, open_detail: bool = False, cancellation: Action | None = None
    ) -> None:
        if (
            not self.active
            or self.receipt is None
            or not self.receipt.detail_id
            or (self.terminal and not (manual or open_detail))
            or (
                not open_detail
                and (self.receipt.store, self.receipt.job_id) in self.commands.pending
            )
            or (self.reads.worker and not (open_detail or cancellation))
        ):
            return
        receipt = self.receipt
        focus = self.focused

        def read() -> tuple[Job | Receipt, ImportedVariant | Problem | None]:
            result = self.commands.receipt_job(receipt)
            imported = None
            if isinstance(result, Job) and result.state == JobState.SUCCEEDED:
                try:
                    imported = completed_import(self.models, result)
                except Problem as error:
                    return result, error
            return result, imported

        def apply(result: tuple[Job | Receipt, ImportedVariant | Problem | None] | Problem) -> None:
            if not self.active or self.receipt != receipt:
                return
            if isinstance(result, Problem):
                self.show_job(result)
                return
            job, imported = result
            self.show_job(job, imported)
            if open_detail and isinstance(job, Job):
                open_receipted_job(self, self.commands, receipt, focus)
            elif cancellation and isinstance(job, Job) and self.can_cancel(receipt, job):
                self.app.push_screen(
                    job_decision(
                        cancellation,
                        job,
                        local=self.commands.running_here == (receipt.store, job.id),
                    ),
                    lambda result: self.confirm_cancel(receipt, job, result),
                )

        self.reads.start(read, apply, manual=manual)

    def can_cancel(self, receipt: Receipt, job: Job) -> bool:
        return (
            self.receipt == receipt
            and (job.review.store, job.id, job.review.digest)
            == (receipt.store, receipt.job_id, receipt.digest)
            and (receipt.store, receipt.job_id) not in self.commands.pending
            and "cancel" in eligible(job, self.offline)
        )

    def confirm_cancel(self, receipt: Receipt, job: Job, result: Result | None) -> None:
        if not self.active or self.receipt != receipt:
            return
        if not result or result.action.id != "cancel.confirm" or not self.can_cancel(receipt, job):
            self.poll_job(manual=True)
            return
        self.reads.stop()
        self.cancel_notice = "Requesting cancellation…"
        self.commands.pending.add((receipt.store, receipt.job_id))
        self.show_job(job)
        self.app.run_worker(self.cancel_import(receipt, job), group="job-commands")

    async def cancel_import(self, receipt: Receipt, expected: Job) -> None:
        target = Target(receipt.store, receipt.job_id, "")
        notice = ""
        try:
            observed = await asyncio.to_thread(
                self.commands.execute, "cancel", target, expected, self.offline
            )
            if observed.review.digest != receipt.digest or not observed.cancel_requested:
                notice = unrecorded_cancellation(observed)
        except Problem as error:
            notice = f"Cancellation not confirmed: {explain(error)}"
        finally:
            self.commands.pending.discard((receipt.store, receipt.job_id))
        if self.is_mounted and self.receipt == receipt:
            self.cancel_notice = notice
            self.poll_job(manual=True)

    def open_cleared_models(self) -> None:
        receipt, focus = self.receipt, self.focused
        if not receipt or not receipt.history_cleared or not self.inspect_models:
            return

        def back(error: Problem | None) -> None:
            if not self.active or self.receipt != receipt:
                return
            if error:
                self.show_cleared(receipt, error=error)
            if focus and focus.is_mounted and focus.display and not focus.disabled:
                self.set_focus(focus, scroll_visible=False)

        self.inspect_models(receipt, self.offline, back)

    def show_cleared(self, receipt: Receipt, *, error: Problem | None = None) -> None:
        self.receipt = receipt
        self.imported = None
        self.stop_polling()
        text = cleared_receipt_text(receipt, model_import=True)
        self.present_transfer(
            (text, explain(error)) if error else (text,),
            "Receipt unavailable" if error else "History cleared",
            "warning",
            actions=("inspect_models",) if self.inspect_models and not error else (),
        )

    def show_job(
        self, result: Job | Receipt | Problem, imported: ImportedVariant | Problem | None = None
    ) -> None:
        if not self.active or self.receipt is None:
            return
        self.imported = imported if isinstance(imported, ImportedVariant) else None
        if isinstance(result, Receipt):
            self.show_cleared(result)
            return
        identity = receipt_text(self.receipt)
        if isinstance(result, Problem):
            self.present_transfer(
                (identity, explain(result)),
                "Job progress unavailable",
                "warning",
            )
            return
        facts = dict(result.review.facts)
        mode = facts.get("mode")
        transfers = tuple(step for step in result.review.steps if step.kind == TRANSFER)
        unit = (
            "Shard"
            if len(transfers) > 1 and all(Path(step.target).suffix == ".gguf" for step in transfers)
            else "File"
        )
        planned = sum(step.size or 0 for step in transfers)
        finished_transfers = tuple(
            (step, progress)
            for step, progress in zip(result.review.steps, result.progress, strict=False)
            if step.kind == TRANSFER and progress.state == "succeeded"
        )
        copied = sum(progress.completed or 0 for _, progress in finished_transfers)
        has_overall_evidence = all(step.size is not None for step in transfers) and all(
            progress.completed is not None or step.size == 0
            for step, progress in finished_transfers
        )
        mode_label = next(
            (item.label for item in TRANSFER_ACTIONS if item.command == mode), "Transfer"
        )
        destination = facts.get("destination")
        status = STATUS[result.state]
        finished = sum(progress.state == "succeeded" for progress in result.progress)
        clock = elapsed_clock(result.state, result.started_at, result.ended_at, time.time())
        lines = [status, f"Steps: {finished} / {len(result.review.steps)} succeeded"]
        if clock:
            lines.append(f"Elapsed: {clock}")
        if not result.state.terminal:
            lines.append(BACK_LEAVES_IMPORT)
        if destination:
            lines.append(_path_fact(f"{mode_label} to: ", str(destination)))
        lines.append(identity)
        steps = ["Import steps"]
        file_number = 0
        for index, step in enumerate(result.review.steps):
            progress = result.progress[index] if index < len(result.progress) else None
            name = Path(step.target).name
            if step.kind == TRANSFER:
                file_number += 1
                caption = _path_fact(f"{file_number}. {mode_label} ", name)
            else:
                caption = "Register model"
            if progress is None:
                state = "No evidence"
            elif progress.state == "running":
                if step.kind == TRANSFER:
                    active = _path_fact(f"{unit} {file_number} of {len(transfers)}: ", name)
                    lines.insert(1, active)
                    if progress.completed is not None:
                        amount = (
                            f"{progress.completed} / {progress.total} B"
                            if progress.total is not None
                            else f"{progress.completed} B · total unknown"
                        )
                        lines.insert(2, f"Transfer: {amount} · current file")
                        if mode == "copy" and has_overall_evidence:
                            lines.insert(3, f"Overall: {copied + progress.completed} / {planned} B")
                state = plain(f"Running {progress.detail}").strip()
            else:
                state = progress_label(progress)
                if progress.state in ("failed", "uncertain", "blocked") and progress.detail:
                    lines.insert(1, _review_line(f"{caption}: {progress.detail}"))
            steps.append(f"{caption}: {state}")
        actions = ["job"]
        if self.can_cancel(self.receipt, result):
            actions.append("cancel")
        if self.cancel_notice:
            lines.insert(0, self.cancel_notice)
        if isinstance(imported, Problem):
            lines.append(f"Imported variant unavailable: {explain(imported)}")
        elif self.imported:
            label = plain(f"{self.imported.model.label} / {self.imported.variant.label}")
            lines.append(f"Registered: {label}")
            lines.append("No profile was saved and no service was started.")
            if self.receipt.submission_id == self.profile_submission:
                actions.append("use_model")
            elif self.model_details:
                actions.append("model")
        tone = "warning"
        if self.imported:
            tone = "success"
        elif result.state in (JobState.RUNNING, JobState.QUEUED):
            tone = "active"
        self.present_transfer(
            tuple(lines),
            status,
            tone,
            review=result.review,
            details=tuple(steps),
            actions=tuple(actions),
        )
        if result.state.terminal:
            self.stop_polling()

    def stop_polling(self) -> None:
        self.terminal = True
        if self.job_poll:
            self.job_poll.stop()
