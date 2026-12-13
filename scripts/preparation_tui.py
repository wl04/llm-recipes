"""Preparation and job screens independent of the service launch form."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from typing import ClassVar

from launcher import ADAPTER_CAPABILITIES, Recipe, refresh_sudo_ticket
from paths import runtime_prefix
from preparation_jobs import JobRecord, job_directory, read_job
from preparation_recovery import iter_jobs, reconcile_job, request_cancel
from preparation_runner import StageCancelled
from recipe_preparation import RecipePreparationPlan, plan_recipe_preparation, prepare_recipe
from rich.text import Text
from terminal_output import STATUS_STYLES
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RichLog, Select, Static, Switch


@dataclass(frozen=True)
class _PreparationInputs:
    root: str
    draft: str | None
    vision: str | None
    asset: str | None


class PreparationScreen(ModalScreen[str]):
    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    PreparationScreen { align: center middle; }
    #prep-dialog { width: 94%; height: 90%; border: round $accent; padding: 0 1; }
    .prep-row { height: auto; align-vertical: middle; }
    .prep-row Label { width: 14; }
    .prep-row Input, .prep-row Select { width: 1fr; }
    #prep-details { height: 1fr; }
    #prep-log { display: none; height: 1fr; }
    #prep-buttons { height: 3; }
    #prep-buttons Button { margin-right: 1; min-width: 8; }
    """

    def __init__(self, recipe: Recipe, models: Path, *, for_verification: bool = False) -> None:
        super().__init__()
        self.recipe = recipe
        self.models = models
        self.for_verification = for_verification
        self._displayed_preview: tuple[_PreparationInputs, RecipePreparationPlan] | None = None
        self.busy = False
        self._job: Path | None = None
        self._summary = ""

    def compose(self) -> ComposeResult:
        recipe = self.recipe
        capabilities = ADAPTER_CAPABILITIES[recipe.adapter]
        vision_labels = {"off": "Off", "on": "GPU", "cpu": "CPU"}
        with Vertical(id="prep-dialog"):
            yield Static(f"Prepare {recipe.name} (does not start a service)", markup=False)
            with Horizontal(classes="prep-row"):
                yield Label("Data root")
                yield Input(str(self.models), id="prep-root", compact=True)
            if len(capabilities.draft_modes) > 1:
                with Horizontal(classes="prep-row"):
                    yield Label("Drafting")
                    yield Switch(recipe.draft == "on", id="prep-draft")
            if len(capabilities.vision_modes) > 1:
                with Horizontal(classes="prep-row"):
                    yield Label("Vision")
                    yield Select(
                        [(vision_labels[value], value) for value in capabilities.vision_modes],
                        value=recipe.vision,
                        allow_blank=False,
                        id="prep-vision",
                        compact=True,
                    )
            if recipe.adapter == "comfyui":
                locks = recipe.directory / "config/workflows"
                workflows = sorted(
                    path.name.removesuffix(".lock.json") for path in locks.glob("*.lock.json")
                )
                with Horizontal(classes="prep-row"):
                    yield Label("Assets")
                    yield Select(
                        [
                            ("Service image", "service"),
                            ("Smoke assets", "smoke"),
                            *((name, f"workflow:{name}") for name in workflows),
                        ],
                        allow_blank=False,
                        value="smoke" if self.for_verification else "service",
                        id="prep-asset",
                        compact=True,
                    )
            with VerticalScroll(id="prep-details"):
                yield Static("Preview the plan before approving it.", id="prep-plan", markup=False)
            yield RichLog(id="prep-log", max_lines=160, wrap=True, min_width=8)
            yield Static("", id="prep-status", markup=False)
            with Horizontal(id="prep-buttons"):
                yield Button("Preview", id="prep-preview")
                yield Button("Prepare", variant="primary", id="prep-confirm", disabled=True)
                yield Button("Cancel job", variant="warning", id="prep-cancel", disabled=True)
                yield Button("Authenticate", id="prep-auth")
                yield Button("Close", id="prep-close")

    def on_mount(self) -> None:
        self.set_interval(0.5, self._show_job)
        if self.for_verification:
            self._begin_preview()
        else:
            self._enable_buttons()

    def _status(self, message: str, style: str = "step") -> None:
        self.query_one("#prep-status", Static).update(Text(message, style=STATUS_STYLES[style]))

    def _approvable_preview(self) -> tuple[_PreparationInputs, RecipePreparationPlan] | None:
        preview = self._displayed_preview
        if self.busy or preview is None:
            return None
        _, plan = preview
        return preview if not plan.blockers and plan.stages else None

    def _enable_buttons(self) -> None:
        for widget in self.query("Input, Select, Switch"):
            widget.disabled = self.busy or self.for_verification
        for button in self.query("#prep-preview, #prep-auth"):
            button.disabled = self.busy
            button.display = not self.busy
        prepare = self.query_one("#prep-confirm", Button)
        prepare.display = not self.busy
        prepare.disabled = self._approvable_preview() is None
        cancel = self.query_one("#prep-cancel", Button)
        cancel.display = self.busy and self._job is not None
        cancel.disabled = not cancel.display

    def _clear_preview(self) -> None:
        self._displayed_preview = None
        self.query_one("#prep-plan", Static).update("Preview the plan before approving it.")

    def _discard_stale_preview(self) -> None:
        self._clear_preview()
        self._enable_buttons()
        self._status("Inputs changed. Preview again.")

    def _invalidate_preview(self) -> None:
        if not self.busy and self._displayed_preview is not None:
            self._discard_stale_preview()

    def on_input_changed(self) -> None:
        self._invalidate_preview()

    def on_select_changed(self) -> None:
        self._invalidate_preview()

    def on_switch_changed(self) -> None:
        self._invalidate_preview()

    def action_close(self) -> None:
        if self.busy:
            self._status("Wait for the operation, or choose Cancel job before closing.", "warning")
        else:
            self.dismiss(self._summary)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "prep-close":
            self.action_close()
        elif action == "prep-cancel" and self._job is not None and self.busy:
            self._cancel(self._job)
        elif action == "prep-auth" and not self.busy:
            self._clear_preview()
            self._enable_buttons()
            try:
                with self.app.suspend():
                    refresh_sudo_ticket()
            except (OSError, ValueError, RuntimeError) as error:
                self._status(str(error), "error")
            else:
                self._status("Authenticated. Preview again.", "success")
        elif action == "prep-preview" and not self.busy:
            self._begin_preview()
        elif action == "prep-confirm":
            self._confirm()

    def _confirm(self) -> None:
        preview = self._approvable_preview()
        if preview is None:
            return
        inputs, plan = preview
        # Control values can change before their Changed messages arrive.
        if inputs != self._read_inputs():
            self._discard_stale_preview()
            return
        self.busy = True
        self._job = None
        self._enable_buttons()
        log = self.query_one("#prep-log", RichLog)
        log.clear()
        log.display = True
        self._status("Rechecking the approved plan…")
        self._prepare(plan)

    def _read_inputs(self) -> _PreparationInputs:
        root = self.query_one("#prep-root", Input).value.strip()
        draft = vision = asset = None
        capabilities = ADAPTER_CAPABILITIES[self.recipe.adapter]
        if len(capabilities.draft_modes) > 1:
            draft = "on" if self.query_one("#prep-draft", Switch).value else "off"
        if len(capabilities.vision_modes) > 1:
            vision = str(self.query_one("#prep-vision", Select).value)
        if self.recipe.adapter == "comfyui":
            selected = str(self.query_one("#prep-asset", Select).value)
            asset = None if selected == "service" else selected
        return _PreparationInputs(root, draft, vision, asset)

    def _begin_preview(self) -> None:
        self._clear_preview()
        self.query_one("#prep-log", RichLog).display = False
        inputs = self._read_inputs()
        if not inputs.root:
            self._enable_buttons()
            self._status("Enter a data root.", "error")
            return
        self.busy = True
        self._enable_buttons()
        self._status("Inspecting the selected inputs…")
        self._preview(inputs)

    @work(thread=True)
    def _preview(self, inputs: _PreparationInputs) -> None:
        try:
            plan = plan_recipe_preparation(
                self.recipe,
                Path(inputs.root),
                asset=inputs.asset,
                draft=inputs.draft,
                vision=inputs.vision,
            )
        except (OSError, ValueError, KeyError, TypeError, SubprocessError) as error:
            self.app.call_from_thread(self._previewed, inputs, None, str(error))
        else:
            self.app.call_from_thread(self._previewed, inputs, plan, "")

    def _previewed(
        self, inputs: _PreparationInputs, plan: RecipePreparationPlan | None, error: str
    ) -> None:
        self.busy = False
        if inputs != self._read_inputs():
            self._discard_stale_preview()
            return
        self._displayed_preview = (inputs, plan) if plan is not None else None
        self._enable_buttons()
        if plan is None:
            self._status(error, "error")
            return
        selected = plan.selection
        text = Text(
            f"Data root: {selected.models}\nRelease: {selected.runtime}\n"
            f"Image: {selected.image}\nPins: {selected.runtime_directory}\n"
        )
        if ADAPTER_CAPABILITIES[selected.adapter].llm_options:
            text.append(
                f"Context: {selected.context}; draft: {selected.draft}; vision: {selected.vision}\n"
            )
        elif selected.assets:
            text.append(f"Assets: {', '.join(selected.assets)}\n")
        for step in plan.stages:
            space = "unknown" if step.peak_bytes is None else f"{step.peak_bytes:,} bytes"
            text.append(
                f"{step.name}: network {'yes' if step.network else 'no'}, "
                f"GPU {'yes' if step.gpu else 'no'}, extra disk {space}\n",
                style="cyan",
            )
            for file in step.files:
                text.append(f"  {file}\n")
        for warning in plan.warnings:
            text.append(f"Warning: {warning}\n", style="yellow")
        for blocker in plan.blockers:
            text.append(f"Blocked: {blocker}\n", style="bold red")
        self.query_one("#prep-plan", Static).update(text)
        if plan.blockers:
            self._status("Preparation is blocked.", "blocked")
        elif plan.stages:
            self._status("Choose Prepare to approve the displayed stages.")
        else:
            self._status("No missing selected artifacts.", "success")

    @work(thread=True)
    def _prepare(self, plan: RecipePreparationPlan) -> None:
        try:
            _, readiness = prepare_recipe(
                plan,
                started=lambda path: self.app.call_from_thread(self._started, path),
                progress=lambda chunk: self.app.call_from_thread(self._log, chunk),
            )
        except StageCancelled as error:
            self.app.call_from_thread(self._finished, str(error), "warning")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, SubprocessError) as error:
            self.app.call_from_thread(self._finished, str(error), "error")
        else:
            self.app.call_from_thread(
                self._finished, f"Preparation verified; readiness: {readiness}", "success"
            )

    def _started(self, directory: Path) -> None:
        self._job = directory
        self._enable_buttons()
        self._show_job()

    def _log(self, chunk: str) -> None:
        self.query_one("#prep-log", RichLog).write(chunk)

    def _show_job(self) -> None:
        if self._job is not None and self.busy:
            try:
                job = read_job(self._job)
            except (OSError, ValueError) as error:
                self._status(str(error), "warning")
            else:
                stages = ", ".join(f"{item.name}: {item.state}" for item in job.stages)
                self._status(f"{job.identifier}: {stages}")

    @work(thread=True, exclusive=True, group="request-cancel")
    def _cancel(self, directory: Path) -> None:
        try:
            request_cancel(directory)
        except (OSError, ValueError) as error:
            self.app.call_from_thread(self._status, str(error), "error")
        else:
            self.app.call_from_thread(
                self._status, "Cancellation requested; waiting for termination.", "warning"
            )

    def _finished(self, summary: str, style: str) -> None:
        self.busy = False
        self._clear_preview()
        self._summary = summary
        self._enable_buttons()
        location = f" · Logs: {self._job}" if self._job else ""
        self._status(summary + location, style)


def _log_tail(directory: Path, record: JobRecord) -> str:
    for stage in reversed(record.stages):
        path = directory / f"{stage.name}.log"
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Not a regular job log: {path}")
            return os.pread(descriptor, 8192, max(0, info.st_size - 8192)).decode(
                "utf-8", "replace"
            )
        finally:
            os.close(descriptor)
    return ""


class PreparationJobsScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    PreparationJobsScreen { align: center middle; }
    #jobs-dialog { width: 94%; height: 90%; border: round $accent; padding: 0 1; }
    #jobs-log { height: 1fr; }
    #jobs-actions { height: 1; }
    #jobs-actions Button { margin-right: 1; min-width: 0; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.busy = False
        self._revision = 0
        self.prefix = runtime_prefix().expanduser().resolve()

    def compose(self) -> ComposeResult:
        with Vertical(id="jobs-dialog"):
            title = Static("Preparation jobs", markup=False)
            title.tooltip = f"Installation prefix: {self.prefix}"
            yield title
            yield Select[str]([], id="jobs-list", prompt="Choose a preparation job", compact=True)
            yield Static("Reading preparation jobs…", id="jobs-status", markup=False)
            yield RichLog(id="jobs-log", max_lines=100, min_width=8, wrap=True)
            with Horizontal(id="jobs-actions"):
                yield Button("Refresh", id="jobs-refresh", compact=True)
                yield Button(
                    "Cancel job", id="jobs-cancel", variant="warning", compact=True, disabled=True
                )
                reconcile = Button("Reconcile", id="jobs-recover", compact=True, disabled=True)
                reconcile.tooltip = "Recover an interrupted job without starting preparation again."
                yield reconcile
                yield Button("Close", id="jobs-close", compact=True)

    def on_mount(self) -> None:
        self._refresh(self._revision)

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss()

    def on_select_changed(self, event: Select.Changed) -> None:
        if self.busy or event.value != event.select.value:
            return
        self._update_job_actions()
        if isinstance(event.value, str):
            self._inspect(event.value, "show")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        selection = self.query_one("#jobs-list", Select).value
        if self.busy:
            return
        if action == "jobs-close":
            self.action_close()
        elif action == "jobs-refresh":
            self._revision += 1
            self._refresh(self._revision)
        elif isinstance(selection, str) and action in {"jobs-cancel", "jobs-recover"}:
            self._set_busy(True)
            self._inspect(selection, action)

    @work(thread=True, exclusive=True, group="job-list")
    def _refresh(self, revision: int) -> None:
        try:
            jobs = sorted(
                (record for _, record in iter_jobs(self.prefix)),
                key=lambda record: record.created_at,
                reverse=True,
            )
        except (OSError, ValueError) as error:
            self.app.call_from_thread(self._show, revision, None, str(error), "", False)
        else:
            self.app.call_from_thread(self._list, revision, jobs)

    def _list(self, revision: int, records: list[JobRecord]) -> None:
        if not self.is_mounted or revision != self._revision or self.busy:
            return
        widget = self.query_one("#jobs-list", Select)
        current = widget.value
        widget.set_options(
            [
                (
                    f"{record.selection.recipe} · {record.state} · {record.identifier}",
                    record.identifier,
                )
                for record in records
            ]
        )
        if records:
            widget.value = (
                current
                if any(record.identifier == current for record in records)
                else records[0].identifier
            )
            if widget.value == current and isinstance(current, str):
                self._inspect(current, "show")
        else:
            self._display("No preparation jobs in this installation.", "")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.query_one("#jobs-list", Select).disabled = busy
        for selector in ("#jobs-refresh", "#jobs-close"):
            self.query_one(selector, Button).disabled = busy
        self._update_job_actions()

    def _update_job_actions(self) -> None:
        selected = isinstance(self.query_one("#jobs-list", Select).value, str)
        for selector in ("#jobs-cancel", "#jobs-recover"):
            self.query_one(selector, Button).disabled = self.busy or not selected

    def _inspect(self, identifier: str, action: str) -> None:
        self._revision += 1
        self._read_details(identifier, action, self._revision)

    @work(thread=True, group="job-details")
    def _read_details(self, identifier: str, action: str, revision: int) -> None:
        directory = job_directory(self.prefix, identifier)
        try:
            if action == "jobs-cancel":
                request_cancel(directory)
            if action == "jobs-recover":
                reconcile_job(self.prefix, identifier)
            record = read_job(directory)
            text = f"{record.state} · {record.selection.models} · Logs: {directory}\n"
            text += "\n".join(
                f"{stage.name}: {stage.state}" + (f" — {stage.error}" if stage.error else "")
                for stage in record.stages
            )
            if action == "jobs-cancel":
                text += (
                    "\nCancellation requested if active; reconcile interrupted work when stopped."
                )
            log = _log_tail(directory, record)
        except (OSError, ValueError, SubprocessError) as error:
            text, log = str(error), ""
        self.app.call_from_thread(self._show, revision, identifier, text, log, action != "show")

    def _show(
        self,
        revision: int,
        identifier: str | None,
        text: str,
        log: str,
        mutation: bool,
    ) -> None:
        if not self.is_mounted or revision != self._revision:
            return
        if mutation:
            self._set_busy(False)
        if identifier is None or self.query_one("#jobs-list", Select).value == identifier:
            self._display(text, log)

    def _display(self, text: str, log: str) -> None:
        self.query_one("#jobs-status", Static).update(text)
        widget = self.query_one("#jobs-log", RichLog)
        widget.clear()
        if log:
            widget.write(log)
