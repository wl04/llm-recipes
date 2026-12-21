"""Storage selection and recovery before the launcher opens a store or binds any commands."""

import asyncio
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.events import Resize
from textual.keys import key_to_character
from textual.widgets import Button, Input, Static

from llm_recipes.application.contracts import (
    StorageDecision,
    StorageHandoff,
    StorageLocation,
    StorageRecoveryPort,
    StorageRecoveryReport,
    StorageRecoveryReview,
)
from llm_recipes.domain.contracts import Problem, Reason

from .appearance import LauncherAppearance
from .components.bar import ActionBar, ActionButton
from .components.frame import ScreenHeading, frame_margin, roomy_rows
from .components.inventory import plain
from .diagnostics.view import storage_path_lines
from .navigation.controls import ControlsOrigin, ControlsOverlay
from .navigation.dialogs import (
    QuitRequested,
    ResizeGuard,
    Result,
    RootScreen,
    confirmation_blocked,
    undersized,
)
from .navigation.quit import QuitDialog
from .navigation.registry import STORAGE_ACTIONS, Context, lookup
from .observations.reads import Reads, explain


class StorageApp(LauncherAppearance, inherit_bindings=False):
    """Hand off only an explicitly initialized or verified store."""

    ENABLE_COMMAND_PALETTE = False
    CSS = (
        files("llm_recipes").joinpath("tui/styles/shell.tcss").read_text(encoding="utf-8")
        + """
        #storage ScreenHeading { margin-bottom: 2; }
        #storage .badge { color: $secondary; }
        #storage-panels { height: 1fr; }
        #storage .storage-panel { height: 7; padding: 1 0; background: $panel; }
        #storage-directory { margin-bottom: 1; }
        #storage.-wide #storage-panels { layout: horizontal; margin-right: 1; }
        #storage.-wide .storage-panel { width: 1fr; height: 9; }
        #storage.-wide #storage-directory { margin: 0 3 0 0; }
        #storage .setup-heading {
            height: 1; margin-bottom: 1; text-style: bold; color: $secondary;
        }
        #storage .storage-panel Static { padding: 0 2; }
        #storage.-roomy .setup-note { margin-top: 1; }
        #storage Input { height: 1; border: none; padding: 0 2; background: $launcher-bar; }
        #storage Input:focus {
            background: $primary; background-tint: transparent;
            color: $launcher-on-focus; text-style: bold;
        }
        #storage Input:focus > .input--selection {
            background: $launcher-on-focus; color: $primary;
        }
        #storage Input:nocolor:focus { text-style: reverse bold; }
        #storage-summary { height: auto; text-style: bold; }
        #storage-details { scrollbar-size-vertical: 1; }
        #storage.-recovery #storage-directory, #storage.-recovery .setup-heading { display: none; }
        #storage.-recovery #storage-preview { height: 1fr; margin-bottom: 1; }
        #storage.-recovery #storage-summary { margin-bottom: 1; }
    """
    )
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key, f"invoke('{item.id}', '{key}')", item.label, show=False)
        for item in STORAGE_ACTIONS
        for key in item.keys
    ]

    def __init__(
        self,
        proposed: Path | None,
        preview: Callable[[Path], StorageLocation] | None,
        initialize: Callable[[StorageLocation], str] | None,
        *,
        recovery: StorageRecoveryPort | None = None,
        blocked: Problem | None = None,
    ) -> None:
        super().__init__()
        self.proposed = str(proposed) if proposed is not None else ""
        self.preview = preview
        self.initialize = initialize
        self.reads = Reads(self, None)
        self.selection: StorageLocation | None = None
        self.selected: Path | None = None
        self.recovery = recovery
        self.initial_problem = blocked
        self.recovering = blocked is not None
        self.recovery_proposed: Path | None = None
        self.report: StorageRecoveryReport | None = None
        self.ready: StorageHandoff | None = None
        self.recovered: StorageHandoff | None = None
        self.inspect_started = False
        self.heading = ScreenHeading()
        self.body = Vertical(id="storage")
        self.saving = False
        self.summary = Static(id="storage-summary")
        self.details = Static()
        self.bar = ActionBar("storage")

    def get_default_screen(self) -> RootScreen:
        return RootScreen()

    def compose(self) -> ComposeResult:
        with self.body:
            yield self.heading
            with Vertical(id="storage-panels"):
                with Vertical(id="storage-directory", classes="storage-panel"):
                    yield Static("Data directory", classes="setup-heading")
                    self.field = Input(
                        value=self.proposed,
                        placeholder="Absolute path to an empty directory",
                        select_on_focus=False,
                    )
                    yield self.field
                    yield Static("Use a new or empty directory.", classes="setup-note")
                    yield Static(
                        "Models, runtimes, conversions and reports go here.", classes="setup-note"
                    )
                with Vertical(id="storage-preview", classes="storage-panel"):
                    yield Static("Storage preview", classes="setup-heading")
                    yield self.summary
                    with VerticalScroll(id="storage-details"):
                        yield self.details
        self.bar.add_class("-frame")
        yield self.bar

    def on_mount(self) -> None:
        self.heading.show_target("Choose a data store", "New location")
        if self.initial_problem is not None:
            self.recovery_required(self.initial_problem)

    def on_unmount(self) -> None:
        self.reads.close()

    def on_resize(self, event: Resize) -> None:
        width = event.size.width
        margin = frame_margin(width)
        self.body.styles.padding = (3 if width >= 160 else 2, margin, 0, margin)
        self.body.set_class(width >= 120, "-wide")
        self.body.set_class(roomy_rows(event.size), "-roomy")
        if self.selection is not None and not self.recovering:
            self.show_preview(self.selection)
        self.call_later(self.check_size)

    def check_size(self) -> None:
        if undersized(self.size):
            if isinstance(self.screen, QuitDialog) and self.screen.compact:
                if confirmation_blocked(self.size):
                    self.screen.dismiss()
            elif not self.saving and not any(isinstance(s, ResizeGuard) for s in self.screen_stack):
                for button in self.screen.query(ActionButton):
                    button.pointer_press.cancel()
                self.push_screen(ResizeGuard())
            return
        if isinstance(self.screen, QuitDialog) and self.screen.compact:
            self.screen.dismiss()
        if isinstance(self.screen, ResizeGuard):
            self.screen.dismiss()
            if isinstance(self.screen, QuitDialog):
                self.screen.review()

    def on_quit_requested(self, event: QuitRequested) -> None:
        if event.origin is not self.screen or self.saving:
            return
        if isinstance(self.screen_stack[-2], QuitDialog):
            event.origin.dismiss()
            return
        self.request_quit()

    def request_quit(self) -> None:
        def edits() -> tuple[str, ...]:
            if self.field.value != self.proposed:
                return ("The storage path edit will be lost.",)
            return ()

        self.push_screen(
            QuitDialog(compact=isinstance(self.screen, ResizeGuard), reads=self.reads, edits=edits)
        )

    def on_input_changed(self) -> None:
        self.check_location()

    def on_input_submitted(self) -> None:
        self.check_location()

    def check_location(self) -> None:
        preview = self.preview
        if self.saving or self.recovering or preview is None:
            return
        path = Path(self.field.value)
        self.selection = None
        self.summary.display = True
        self.summary.update("Checking location…")
        self.details.update("")
        self.bar.present(
            Context("storage", "Checking location"), "Cancel leaves the directory unchanged."
        )

        def present(result: StorageLocation | Problem) -> None:
            if Path(self.field.value) != path:
                return
            if isinstance(result, Problem):
                self.refused(result)
                return
            self.selection = result
            self.summary.display = False
            self.show_preview(result)
            self.bar.present(
                Context("storage"),
                "Check that the drive is mounted. Cancel leaves the directory unchanged.",
            )

        self.reads.start(lambda: preview(path), present)

    def show_preview(self, location: StorageLocation) -> None:
        muted = self.get_theme_variable_defaults()["launcher-muted"]
        available = f"{location.available / (1 << 30):,.1f}".removesuffix(".0")
        preview = Text()
        for label, value in (
            ("Filesystem", location.filesystem or "unknown"),
            ("Available", f"{available} GiB"),
            ("Measured at", str(location.ancestor)),
        ):
            if preview:
                preview.append("\n\n" if self.body.has_class("-roomy") else "\n")
            preview.append(f"{label:<16}", muted)
            preview.append(plain(value))
        self.details.update(preview)

    def refused(self, error: Problem) -> None:
        self.selection = None
        self.summary.display = True
        self.summary.update("Location unavailable")
        self.details.update(Text(explain(error)))
        if error.reason == Reason.UNCERTAIN:
            self.recovery_proposed = Path(self.field.value)
            self.recovery_required(error)
            return
        self.bar.present(
            Context("storage", explain(error)), "Edit the path or press Enter to retry", "failed"
        )

    def recovery_required(self, error: Problem) -> None:
        self.reads.stop()
        self.recovering = True
        self.report = None
        self.ready = None
        self.field.disabled = True
        self.body.add_class("-recovery")
        self.summary.display = True
        self.heading.show_target("Storage recovery", "Registered location")
        self.summary.update("Storage needs inspection")
        lines = [error.detail]
        if self.recovery_proposed is not None:
            lines.append(f"Proposed data: {self.recovery_proposed}")
        lines.append("Inspect the registered location before continuing. No repair is automatic.")
        self.details.update(Text("\n".join(map(plain, lines))))
        action = "recheck" if self.inspect_started else "inspect"
        self.recovery_controls((action,), "Inspect storage or exit", focus=action)

    def recovery_controls(self, actions: tuple[str, ...], message: str, *, focus: str = "") -> None:
        self.bar.present(Context("storage", actions=("recovery", *actions)), message)
        if focus:
            self.call_after_refresh(self.focus_recovery, focus)

    def focus_recovery(self, command: str) -> None:
        if len(self.screen_stack) == 1 and not undersized(self.size):
            for button in self.bar.buttons:
                if button.item.command == command and button.display and not button.disabled:
                    button.focus()
                    break

    def inspect_recovery(self) -> None:
        if self.recovery is None:
            return
        self.inspect_started = True
        self.report = None
        self.ready = None
        self.summary.update("Checking storage…")
        self.details.update(Text("Inspection does not change storage or settings."))
        self.recovery_controls((), "Inspecting storage…")
        recovery, proposed = self.recovery, self.recovery_proposed
        self.reads.start(lambda: recovery.inspect(proposed), self.show_recovery)

    def show_recovery(self, result: StorageRecoveryReport | Problem) -> None:
        if isinstance(result, Problem):
            self.recovery_required(result)
            return
        self.report = result
        finding = result.registered or result.effective
        review = result.review
        if review:
            summary = "Registered store verified"
        elif result.blocker:
            summary = "Storage recovery blocked"
        else:
            summary = finding.detail
        self.summary.update(Text(plain(summary)))
        lines = [result.blocker] if result.blocker else []
        if review is None:
            lines.append(finding.remedy or "Recheck the registered storage. Keep the state intact.")
        elif StorageDecision.SAVE in review.decisions:
            lines.append("Review saving this location without creating or moving a store.")
        if finding.expected:
            lines.append(f"Supported: {finding.expected}")
        if finding.observed:
            lines.append(f"Observed: {finding.observed}")
        if result.effective.storage_paths is not None:
            lines.extend(storage_path_lines(result.effective.storage_paths))
        if self.recovery_proposed is not None:
            lines.append(f"Proposed data: {self.recovery_proposed}")
        self.details.update(Text("\n".join(map(plain, filter(None, lines)))))
        actions = ["recheck"]
        if review:
            actions.extend(
                "review" if action == StorageDecision.SAVE else str(action)
                for action in review.decisions
            )
        focus = "review" if "review" in actions else "recheck"
        self.recovery_controls(tuple(actions), "Read only / Recheck storage", focus=focus)

    def review_save(self, review: StorageRecoveryReview) -> None:
        self.summary.update("Review storage setting")
        lines = (
            f"Setting: {review.settings.name}",
            f"Configuration directory: {review.settings.parent}",
            "Current data setting: not saved",
            f"Save data location: {review.data}",
            "Keep the existing database and registration. Do not move any data.",
        )
        self.details.update(Text("\n".join(map(plain, lines))))
        self.query_one("#storage-details", VerticalScroll).scroll_home(animate=False)
        self.recovery_controls(
            ("back", "save-registered"), "Confirm only this setting", focus="back"
        )

    def recovery_action(self, command: str) -> None:
        if command in ("inspect", "recheck"):
            self.inspect_recovery()
            return
        if self.bar.layout_result.blocked or self.recovery is None:
            return
        if command == "continue" and self.ready is not None:
            self.handoff(self.ready)
            return
        if self.report is None or self.report.review is None:
            return
        review = self.report.review
        if command == "review":
            self.review_save(review)
        elif command == "back":
            self.show_recovery(self.report)
        else:
            decision = {
                "save-registered": StorageDecision.SAVE,
                "session": StorageDecision.SESSION,
                "continue": StorageDecision.CONTINUE,
            }.get(command)
            if decision is not None:
                recovery = self.recovery
                self.saving = self.bar.disabled = True
                self.recovery_controls((), "Checking reviewed storage…")
                self.run_worker(self.resolve_recovery(recovery, review, decision), group="commands")

    async def resolve_recovery(
        self,
        recovery: StorageRecoveryPort,
        review: StorageRecoveryReview,
        decision: StorageDecision,
    ) -> None:
        try:
            handoff = await asyncio.to_thread(recovery.resolve, review, decision)
        except Problem as error:
            self.recovery_required(error)
        else:
            if decision == StorageDecision.SAVE:
                self.ready = handoff
                self.summary.update("Registered location saved")
                self.details.update(
                    Text(plain(f"Data: {handoff.data}") + "\nThe same store is ready.")
                )
                self.recovery_controls(
                    ("continue", "recheck"), "Storage verified", focus="continue"
                )
            elif undersized(self.size):
                self.ready = handoff
                self.recovery_controls(("continue", "recheck"), "Storage verified")
            else:
                self.handoff(handoff)
        finally:
            self.saving = self.bar.disabled = False
            self.check_size()

    def handoff(self, handoff: StorageHandoff) -> None:
        self.recovered = handoff
        self.exit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, ActionButton):
            self.action_invoke(event.button.item.id)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "invoke" and parameters:
            identifier, *keys = parameters
            if (
                keys
                and isinstance(self.focused, Input)
                and key_to_character(str(keys[0])) is not None
            ):
                return False
            return (
                not self.saving
                and len(self.screen_stack) == 1
                and not undersized(self.size)
                and lookup(str(identifier)).availability(self.bar.context) is True
            )
        return super().check_action(action, parameters)

    def action_invoke(self, identifier: str, key: str = "") -> None:
        if self.check_action("invoke", (identifier, key)) is not True:
            return
        item = lookup(identifier)
        if item.command == "cancel":
            self.exit()
        elif item.command == "edit":
            self.field.focus()
        elif item.command == "reset":
            self.field.focus()
            if self.field.value == self.proposed:
                self.check_location()
            else:
                self.field.value = self.proposed
        elif item.destination == "quit":
            self.request_quit()
        elif item.destination in ("more", "help"):
            overflow = self.bar.layout_result.overflow
            if item.destination == "help" or overflow:
                focus = self.focused
                self.push_screen(
                    ControlsOverlay(
                        "more" if item.destination == "more" else "help",
                        ControlsOrigin(
                            "Storage recovery" if self.recovering else "Choose a data store",
                            self.bar.message,
                            task="Storage tasks",
                        ),
                        self.bar.context,
                        overflow=overflow,
                        typing=isinstance(focus, Input),
                    ),
                    self.restore,
                )
        elif self.recovering:
            self.recovery_action(item.command)
        elif (
            item.destination == "profiles"
            and not self.bar.layout_result.blocked
            and self.selection
            and self.selection.path == Path(self.field.value)
        ):
            self.saving = True
            self.field.disabled = True
            self.bar.disabled = True
            self.bar.present(Context("storage"), "Initializing storage…")
            self.run_worker(self.save(self.selection), group="commands")

    def restore(self, result: Result | None) -> None:
        if result:
            self.action_invoke(result.action.id)

    async def save(self, selection: StorageLocation) -> None:
        initialize = self.initialize
        if initialize is None:
            raise RuntimeError("Storage initialization service is required")
        try:
            await asyncio.to_thread(initialize, selection)
        except Problem as error:
            self.saving = False
            self.bar.disabled = False
            self.field.disabled = False
            self.field.focus()
            self.refused(error)
            self.check_size()
        else:
            self.selected = selection.path
            self.exit()
