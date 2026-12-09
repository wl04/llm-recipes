"""Complete-removal and selective-clean screens with a previewed, confirmed scope."""

from collections.abc import Sequence
from pathlib import Path
from subprocess import SubprocessError
from typing import ClassVar

from launcher import Recipe, refresh_sudo_ticket
from paths import runtime_prefix
from recipe_ids import canonical_recipe_id
from removal_cli import CHECKOUT, trial_registries
from removal_execution import execute_removal, recover_removal
from removal_journal import removal_journal_state, removal_operations
from removal_safety import REMOVAL_CATEGORIES, RemovalPlan, plan_removal
from rich.text import Text
from terminal_output import STATUS_STYLES
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Static

WORKER_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, SubprocessError)
CATEGORY_PREFIX = "removal-category-"


class RemovalScreen(ModalScreen[str]):
    """Delete one recipe's owned artifacts after a preview and an explicit confirmation."""

    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    RemovalScreen { align: center middle; }
    #removal-dialog { width: 94%; height: 92%; border: round $error; padding: 0 1; }
    #removal-details { height: 1fr; }
    #removal-buttons { height: 3; }
    #removal-buttons Button { margin-right: 1; min-width: 8; }
    """

    def __init__(self, recipe: Recipe, models: Path, *, clean: bool = False) -> None:
        super().__init__()
        self.recipe = recipe
        self.models = models
        self.clean = clean
        self.plan: RemovalPlan | None = None
        self.busy = False
        self.armed = False
        self.registries: tuple[Path, ...] = ()
        self.pending: tuple[str, ...] = ()
        self._operation: str | None = None
        self._summary = ""
        self._checkboxes: list[Checkbox] = []

    @property
    def kind(self) -> str:
        return "Clean" if self.clean else "Remove"

    @property
    def _action_label(self) -> str:
        return "Clean selected" if self.clean else "Remove recipe"

    def _make_checkbox(self, label: str, *, identifier: str, disabled: bool = False) -> Checkbox:
        """Build a screen checkbox that later state changes can reach without a query."""
        checkbox = Checkbox(label, id=identifier, disabled=disabled, compact=True)
        self._checkboxes.append(checkbox)
        return checkbox

    def compose(self) -> ComposeResult:
        with Vertical(id="removal-dialog"):
            yield Static(f"{self.kind} {self.recipe.name}", id="removal-title", markup=False)
            yield Static(
                "Deletions are permanent. A container that mounts the scope or a pending removal "
                "journal blocks execution; shared images, caches, and other recipes stay."
                if self.clean
                else "Deletions are permanent. The recipe definition in the checkout stays. "
                "A container that mounts the scope or a pending removal journal blocks execution.",
                markup=False,
            )
            yield Input(str(self.models), id="removal-root", compact=True)
            if self.clean:
                with Horizontal(id="removal-categories"):
                    for category in REMOVAL_CATEGORIES:
                        yield self._make_checkbox(category, identifier=CATEGORY_PREFIX + category)
            with VerticalScroll(id="removal-details"):
                yield Static(
                    "Preview the exact paths, transfers, and user data before confirming.",
                    id="removal-scope",
                    markup=False,
                )
            yield self._make_checkbox(
                "Authorize deleting recipe-owned user data",
                identifier="removal-user-data",
                disabled=True,
            )
            yield self._make_checkbox(
                "Allow a verified copy when neither a hard link nor a reflink is available",
                identifier="removal-allow-copy",
                disabled=True,
            )
            yield Static("", id="removal-status", markup=False)
            with Horizontal(id="removal-buttons"):
                yield Button("Preview", id="removal-preview")
                yield Button("Authenticate", id="removal-auth")
                yield Button("Reconcile", id="removal-recover", variant="warning", disabled=True)
                yield Button(
                    self._action_label, variant="error", disabled=True, id="removal-confirm"
                )
                yield Button("Close", id="removal-close")

    def _status(self, message: str, style: str = "step") -> None:
        self.query_one("#removal-status", Static).update(Text(message, style=STATUS_STYLES[style]))

    def _checkbox(self, identifier: str) -> Checkbox:
        for checkbox in self._checkboxes:
            if checkbox.id == identifier:
                return checkbox
        raise LookupError(f"Missing checkbox: {identifier}")

    def _controls(self) -> None:
        """Mirror the operation state onto every widget of this screen."""
        self.query_one("#removal-preview", Button).disabled = self.busy
        self.query_one("#removal-root", Input).disabled = self.busy
        self.query_one("#removal-auth", Button).disabled = self.busy
        plan = self.plan
        for checkbox in self._checkboxes:
            if checkbox.id == "removal-user-data":
                checkbox.disabled = self.busy or plan is None or not plan.inventory.user_data
            elif checkbox.id == "removal-allow-copy":
                checkbox.disabled = self.busy or plan is None or not plan.transfers
            else:
                checkbox.disabled = self.busy
        confirm = self.query_one("#removal-confirm", Button)
        confirm.disabled = (
            self.busy
            or plan is None
            or bool(plan.blockers)
            or bool(self.pending)
            or not plan.inventory.artifacts
        )
        confirm.label = "Confirm" if self.armed else self._action_label
        recover = self.query_one("#removal-recover", Button)
        recover.disabled = self.busy or (self._operation is None and not self.pending)

    def _invalidate(self) -> None:
        if not self.busy:
            self.plan = None
            self.armed = False
            self._controls()

    def on_input_changed(self) -> None:
        self._invalidate()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if self.busy:
            return
        if (event.checkbox.id or "").startswith(CATEGORY_PREFIX):
            self._invalidate()
        else:
            self.armed = False
            self._controls()

    def action_close(self) -> None:
        if self.busy:
            self._status(
                "Wait for the operation to finish. An interrupted run stays recoverable.", "warning"
            )
        else:
            self.dismiss(self._summary)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "removal-close":
            self.action_close()
        elif action == "removal-auth" and not self.busy:
            self._authenticate()
        elif action == "removal-preview" and not self.busy:
            self._start_preview()
        elif action == "removal-recover" and not self.busy and self._operation is not None:
            self._start_recovery()
        elif action == "removal-confirm" and not self.busy and self.plan is not None:
            self._confirm()

    def _authenticate(self) -> None:
        try:
            with self.app.suspend():
                refresh_sudo_ticket()
        except (OSError, ValueError, RuntimeError) as error:
            self._status(str(error), "error")
        else:
            self._invalidate()
            self._status("Authenticated. Preview again.", "success")

    def _selected_categories(self) -> tuple[str, ...]:
        """Return the checked cleanup categories in the order the plan reports them."""
        checked = {
            (checkbox.id or "").removeprefix(CATEGORY_PREFIX)
            for checkbox in self._checkboxes
            if (checkbox.id or "").startswith(CATEGORY_PREFIX) and checkbox.value
        }
        return tuple(kind for kind in REMOVAL_CATEGORIES if kind in checked)

    def _start_preview(self) -> None:
        root = self.query_one("#removal-root", Input).value.strip()
        if not root:
            self._status("Enter a data root.", "error")
            return
        selected = self._selected_categories()
        if self.clean and not selected:
            self._status("Select at least one category to clean.", "error")
            return
        self.plan = None
        self.armed = False
        self.pending = ()
        self.busy = True
        self._controls()
        self._status("Inspecting the selected data root…")
        self._preview(Path(root), selected if self.clean else None)

    @work(thread=True)
    def _preview(self, models: Path, categories: Sequence[str] | None) -> None:
        prefix = runtime_prefix().expanduser().resolve()
        try:
            plan = plan_removal(
                prefix,
                models,
                canonical_recipe_id(self.recipe.name),
                categories=tuple(categories) if categories is not None else None,
            )
            registries = trial_registries(CHECKOUT, ())
            pending = tuple(
                operation
                for operation in removal_operations(prefix)
                if removal_journal_state(prefix, operation) != "complete"
            )
        except WORKER_ERRORS as error:
            self.app.call_from_thread(self._previewed, None, (), (), str(error))
        else:
            self.app.call_from_thread(self._previewed, plan, registries, pending, "")

    def _previewed(
        self,
        plan: RemovalPlan | None,
        registries: tuple[Path, ...],
        pending: tuple[str, ...],
        error: str,
    ) -> None:
        self.plan = plan
        self.registries = registries
        self.pending = pending
        self._operation = pending[0] if pending else None
        self.busy = False
        self.armed = False
        self._controls()
        if plan is None:
            self._status(error, "error")
            return
        self.query_one("#removal-scope", Static).update(self._describe(plan, registries, pending))
        if pending:
            self._status(
                f"Removal journal {pending[0]} awaits reconciliation; choose Reconcile.", "blocked"
            )
        elif plan.blockers:
            self._status(f"{self.kind} is blocked.", "blocked")
        elif not plan.inventory.artifacts:
            self._status("No recipe-owned artifacts are in the selected scope.", "success")
        else:
            self._status(f"Choose {self._action_label} to review the deletion.", "warning")

    def _describe(
        self,
        plan: RemovalPlan,
        registries: tuple[Path, ...],
        pending: tuple[str, ...],
    ) -> Text:
        inventory = plan.inventory
        text = Text(f"{self.kind} {inventory.recipe} in {inventory.models}\n")
        text.append(
            f"Trial registries: {', '.join(str(path) for path in registries)}\n", style="dim"
        )
        for artifact in inventory.artifacts:
            text.append(f"delete {artifact.kind}: {artifact.path}\n")
        for artifact in plan.excluded:
            text.append(f"kept outside selected categories: {artifact.path}\n", style="dim")
        for path in inventory.shared:
            text.append(f"retained shared resource: {path}\n", style="cyan")
        for transfer in plan.transfers:
            text.append(
                f"preserve: {transfer.link} from {transfer.source} "
                f"({transfer.logical_bytes:,} bytes)\n",
                style="cyan",
            )
        space = plan.space
        text.append(
            f"space: {space.logical_bytes:,} bytes in scope; estimated reclaimable "
            f"{space.reclaimable_bytes:,} bytes; extra space for independent copies up to "
            f"{space.staging_bytes:,} bytes\n",
            style="dim",
        )
        for path in inventory.user_data:
            text.append(f"user data (destructive): {path}\n", style="yellow")
        for operation in pending:
            text.append(f"pending removal journal: {operation}\n", style="yellow")
        for blocker in plan.blockers:
            text.append(f"Blocked: {blocker}\n", style="bold red")
        return text

    def _confirm(self) -> None:
        plan = self.plan
        if plan is None:
            return
        user_data = self._checkbox("removal-user-data")
        if plan.inventory.user_data and not user_data.value:
            self._status(
                f"{self.kind} covers {len(plan.inventory.user_data)} recipe-owned user-data "
                "path(s); authorize deleting them first.",
                "warning",
            )
            return
        if not self.armed:
            self.armed = True
            self._controls()
            self.query_one("#removal-confirm", Button).focus()
            self._status(
                f"Choose Confirm to delete {len(plan.inventory.artifacts)} path(s) in "
                f"{plan.inventory.models}; {len(plan.transfers)} retained consumer path(s) are "
                "published before any deletion.",
                "warning",
            )
            return
        self.armed = False
        self.busy = True
        self._operation = None
        self._controls()
        self._status("Revalidating the approved scope under the data-root lock…")
        self._execute(
            plan,
            self.registries,
            user_data.value,
            self._checkbox("removal-allow-copy").value,
        )

    @work(thread=True)
    def _execute(
        self,
        plan: RemovalPlan,
        registries: tuple[Path, ...],
        confirm_user_data: bool,
        allow_copy: bool,
    ) -> None:
        try:
            result = execute_removal(
                plan,
                checkout=CHECKOUT,
                trial_registries=registries,
                confirm=True,
                confirm_user_data=confirm_user_data,
                allow_copy=allow_copy,
                started=lambda operation: self.app.call_from_thread(
                    self._journal_started, operation
                ),
            )
        except WORKER_ERRORS as error:
            self.app.call_from_thread(self._finished, str(error), "error")
        else:
            self.app.call_from_thread(
                self._finished,
                f"Deleted {len(result.deleted)} path(s) and preserved "
                f"{len(result.preserved)} retained consumer(s)",
                "success",
            )

    def _journal_started(self, operation: str) -> None:
        self._operation = operation
        self._controls()

    def _finished(self, summary: str, style: str) -> None:
        self.busy = False
        self.armed = False
        self.plan = None
        if style == "error" and self._operation is not None:
            summary += f" · Journal {self._operation} needs reconciliation"
            if "authentication" in summary:
                summary += " · Authenticate and preview again"
        self._summary = summary
        self._controls()
        self._status(summary, style)

    def _start_recovery(self) -> None:
        root = self.query_one("#removal-root", Input).value.strip()
        operation = self._operation
        if not root or operation is None:
            self._status("Enter a data root before reconciling.", "error")
            return
        allow_copy = self._checkbox("removal-allow-copy").value
        self.busy = True
        self._controls()
        self._status(f"Reconciling removal journal {operation}…")
        self._reconcile(Path(root), operation, allow_copy)

    @work(thread=True)
    def _reconcile(self, models: Path, operation: str, allow_copy: bool) -> None:
        prefix = runtime_prefix().expanduser().resolve()
        try:
            state = removal_journal_state(prefix, operation)
            registries = trial_registries(CHECKOUT, ())
            result = recover_removal(
                prefix,
                models,
                operation,
                checkout=CHECKOUT,
                trial_registries=registries,
                allow_copy=allow_copy,
            )
        except WORKER_ERRORS as error:
            self.app.call_from_thread(self._finished, str(error), "error")
        else:
            self.app.call_from_thread(
                self._reconciled, operation, state, registries, result.deleted, result.preserved
            )

    def _reconciled(
        self,
        operation: str,
        state: str,
        registries: tuple[Path, ...],
        deleted: tuple[Path, ...],
        preserved: tuple[Path, ...],
    ) -> None:
        self.busy = False
        self.armed = False
        self.plan = None
        self.registries = registries
        self.pending = tuple(item for item in self.pending if item != operation)
        self._operation = self.pending[0] if self.pending else None
        complete = state == "complete"
        summary = (
            "No pending removal journal; nothing to apply"
            if complete
            else f"Reconciled {operation}: published {len(deleted)} pending path(s) and preserved "
            f"{len(preserved)} retained consumer(s)"
        )
        self._summary = summary
        self._controls()
        self._status(summary, "reused" if complete else "success")
