"""Preparation and job screens independent of the service launch form."""

import asyncio
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from subprocess import SubprocessError
from typing import ClassVar

from job_progress_tui import OWNED_JOB_GROUP, JobRecorded, replace_log_tail
from launcher import ADAPTER_CAPABILITIES, Recipe, discover_recipes, refresh_sudo_ticket
from preparation_jobs import JobRecord, PreparationSelection, job_directory, read_job
from preparation_recovery import reconcile_job, request_cancel
from preparation_runner import StageCancelled
from recipe_preparation import RecipePreparationPlan, plan_recipe_preparation, prepare_recipe
from rich.text import Text
from terminal_output import STATUS_STYLES
from textual import work
from textual.app import App, ComposeResult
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

    def __init__(
        self,
        recipe: Recipe,
        models: Path,
        *,
        for_verification: bool = False,
        auto_preview: bool = False,
        on_view_job: Callable[[Path], None] | None = None,
        prefix: Path | None = None,
        retry_selection: PreparationSelection | None = None,
    ) -> None:
        super().__init__()
        self.recipe = recipe
        self.models = models
        self.for_verification = for_verification
        self.auto_preview = auto_preview or for_verification
        self._on_view_job = on_view_job
        self._prefix = prefix
        self._retry_selection = retry_selection
        self._displayed_preview: tuple[_PreparationInputs, RecipePreparationPlan] | None = None
        self.busy = False
        self._hidden = False
        self._previewing = False
        self._job: Path | None = None
        self._summary = ""

    def compose(self) -> ComposeResult:
        recipe = self.recipe
        retry = self._retry_selection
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
                    yield Switch((retry.draft if retry else recipe.draft) == "on", id="prep-draft")
            if len(capabilities.vision_modes) > 1:
                with Horizontal(classes="prep-row"):
                    yield Label("Vision")
                    yield Select(
                        [(vision_labels[value], value) for value in capabilities.vision_modes],
                        value=retry.vision if retry else recipe.vision,
                        allow_blank=False,
                        id="prep-vision",
                        compact=True,
                    )
            if recipe.adapter == "comfyui":
                initial_asset = retry.assets[0] if retry and retry.assets else "service"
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
                        value="smoke" if self.for_verification else initial_asset,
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
                yield Button("View job", id="prep-view-job", compact=True)
                yield Button("Hide progress", id="prep-hide", compact=True)
                yield Button("Authenticate", id="prep-auth")
                yield Button("Close", id="prep-close")

    def on_mount(self) -> None:
        self.set_interval(0.5, self._show_job)
        if self.auto_preview:
            self._begin_preview()
        else:
            self._enable_buttons()

    def _status(self, message: str, style: str = "step") -> None:
        if self._hidden:
            return
        self.query_one("#prep-status", Static).update(Text(message, style=STATUS_STYLES[style]))

    def _approvable_preview(self) -> tuple[_PreparationInputs, RecipePreparationPlan] | None:
        preview = self._displayed_preview
        if self.busy or preview is None:
            return None
        _, plan = preview
        return preview if not plan.blockers and plan.stages else None

    def _enable_buttons(self) -> None:
        for widget in self.query("Input, Select, Switch"):
            widget.disabled = self.busy or self._previewing or self.for_verification
        for button in self.query("#prep-preview, #prep-auth"):
            button.disabled = self.busy or self._previewing
            button.display = not self.busy
        prepare = self.query_one("#prep-confirm", Button)
        prepare.display = not self.busy
        prepare.disabled = self._approvable_preview() is None
        cancel = self.query_one("#prep-cancel", Button)
        cancel.display = self.busy and self._job is not None
        cancel.disabled = not cancel.display
        self.query_one("#prep-hide", Button).display = self.busy and not self.for_verification
        self.query_one("#prep-view-job", Button).display = (
            self._job is not None and self._on_view_job is not None
        )

    def _clear_preview(self) -> None:
        self._displayed_preview = None
        self.query_one("#prep-plan", Static).update("Preview the plan before approving it.")

    def _discard_stale_preview(self) -> None:
        self._clear_preview()
        self._enable_buttons()
        self._status("Inputs changed. Preview again.")

    def _invalidate_preview(self) -> None:
        if (
            not self.busy
            and self._displayed_preview is not None
            and self._displayed_preview[0] != self._read_inputs()
        ):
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
        elif action == "prep-hide" and self.busy and not self.for_verification:
            self._hidden = True
            self.dismiss("")
        elif action == "prep-view-job" and self._on_view_job is not None and self._job is not None:
            self._hidden = True
            self.dismiss(self._summary)
            self.app.call_later(self._on_view_job, self._job)
        elif action == "prep-cancel" and self._job is not None and self.busy:
            self._cancel(self._job)
        elif action == "prep-auth" and not (self.busy or self._previewing):
            self._clear_preview()
            self._enable_buttons()
            try:
                with self.app.suspend():
                    refresh_sudo_ticket()
            except (OSError, ValueError, RuntimeError) as error:
                self._status(str(error), "error")
            else:
                self._status("Authenticated. Preview again.", "success")
        elif action == "prep-preview" and not (self.busy or self._previewing):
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
        self.app.run_worker(
            partial(self._prepare, self.app, plan), thread=True, group=OWNED_JOB_GROUP
        )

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
        self._previewing = True
        self._enable_buttons()
        self._status("Inspecting the selected inputs…")
        self._preview(inputs)

    @work
    async def _preview(self, inputs: _PreparationInputs) -> None:
        try:
            plan = await asyncio.to_thread(
                plan_recipe_preparation,
                self.recipe,
                Path(inputs.root),
                asset=inputs.asset,
                context=self._retry_selection.context if self._retry_selection else None,
                draft=inputs.draft,
                vision=inputs.vision,
            )
        except (OSError, ValueError, KeyError, TypeError, SubprocessError) as error:
            self._previewed(inputs, None, str(error))
        else:
            self._previewed(inputs, plan, "")

    def _previewed(
        self, inputs: _PreparationInputs, plan: RecipePreparationPlan | None, error: str
    ) -> None:
        self._previewing = False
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

    def _prepare(self, app: App[object], plan: RecipePreparationPlan) -> None:
        try:
            _, readiness = prepare_recipe(
                plan,
                prefix=self._prefix,
                started=lambda path: app.call_from_thread(self._started, path),
                progress=lambda chunk: app.call_from_thread(self._log, chunk),
            )
        except StageCancelled as error:
            app.call_from_thread(self._finished, str(error), "warning")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, SubprocessError) as error:
            app.call_from_thread(self._finished, str(error), "error")
        else:
            app.call_from_thread(
                self._finished, f"Preparation verified; readiness: {readiness}", "success"
            )

    def _started(self, directory: Path) -> None:
        self._job = directory
        self.app.post_message(JobRecorded())
        if self._hidden:
            return
        self._enable_buttons()
        self._show_job()

    def _log(self, chunk: str) -> None:
        if self._hidden:
            return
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
        if self._hidden:
            self.app.notify(
                summary,
                title="Preparation",
                severity="error" if style == "error" else "information",
            )
            return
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

    def __init__(self, *, prefix: Path, selected: str) -> None:
        super().__init__()
        self.busy = False
        self._revision = 0
        self._observing = False
        self._log: str | None = None
        self.prefix = prefix
        self._selected = selected
        self._retry_record: JobRecord | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="jobs-dialog"):
            title = Static(f"Preparation job {self._selected[:8]}", markup=False)
            title.tooltip = f"Installation prefix: {self.prefix}"
            yield title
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
                yield Button("Review retry…", id="jobs-retry", compact=True, disabled=True)
                yield Button("Close", id="jobs-close", compact=True)

    def on_mount(self) -> None:
        self._update_job_actions()
        self._observe_selected()
        self.set_interval(2, self._observe_selected)

    def _observe_selected(self) -> None:
        if not self.busy and not self._observing:
            self._inspect("show")

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if self.busy:
            return
        if action == "jobs-close":
            self.action_close()
        elif action == "jobs-refresh":
            self._observe_selected()
        elif action in {"jobs-cancel", "jobs-recover"}:
            self._set_busy(True)
            self._inspect(action)
        elif action == "jobs-retry" and self._retry_record is not None:
            self._revision += 1
            self._observing = False
            self._set_busy(True)
            self._open_retry(self._retry_record)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for selector in ("#jobs-refresh", "#jobs-close"):
            self.query_one(selector, Button).disabled = busy
        self._update_job_actions()

    def _update_job_actions(self) -> None:
        for selector in ("#jobs-cancel", "#jobs-recover"):
            self.query_one(selector, Button).disabled = self.busy
        retry = self.query_one("#jobs-retry", Button)
        retry.display = self._retry_record is not None
        retry.disabled = self.busy

    @work
    async def _open_retry(self, expected: JobRecord) -> None:
        try:
            recipe = await asyncio.to_thread(self._retry_recipe, expected)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.query_one("#jobs-status", Static).update(f"Cannot review retry: {error}")
        else:
            self.app.push_screen(
                PreparationScreen(
                    recipe,
                    Path(expected.selection.models),
                    prefix=self.prefix,
                    retry_selection=expected.selection,
                    auto_preview=True,
                ),
                lambda _: self._observe_selected(),
            )
        finally:
            self._set_busy(False)

    def _retry_recipe(self, expected: JobRecord) -> Recipe:
        current = read_job(job_directory(self.prefix, self._selected))
        if expected != current or current.state not in {"failed", "cancelled"}:
            raise ValueError("Preparation job changed; refresh before reviewing the retry")
        selection = current.selection
        recipes = discover_recipes(
            self.prefix / "app/recipes", name=selection.recipe, prefix=self.prefix, bounded=True
        )
        if (recipe := recipes.get(selection.recipe)) is None or recipe.adapter != selection.adapter:
            raise ValueError("The installed recipe is missing or no longer uses the same adapter")
        if selection.assets and selection.assets != ("smoke",):
            asset = selection.assets[0]
            workflow = asset.removeprefix("workflow:")
            lock = recipe.directory / "config/workflows" / f"{workflow}.lock.json"
            if len(selection.assets) != 1 or workflow == asset or not lock.is_file():
                raise ValueError("The reviewed asset scope is no longer available")
        return recipe

    def _inspect(self, action: str) -> None:
        self._observing = True
        self._revision += 1
        self._read_details(action, self._revision)

    @work(thread=True, group="job-details")
    def _read_details(self, action: str, revision: int) -> None:
        directory = job_directory(self.prefix, self._selected)
        try:
            if action == "jobs-cancel":
                request_cancel(directory)
            if action == "jobs-recover":
                reconcile_job(self.prefix, self._selected)
            record = read_job(directory)
            text = (
                f"{record.selection.recipe} · {record.state} · {record.selection.models} · "
                f"Logs: {directory}\n"
            )
            text += "\n".join(
                f"{stage.name}: {stage.state}"
                + (f" · Reused image {stage.reused_image}" if stage.reused_image else "")
                + (f" — {stage.error}" if stage.error else "")
                for stage in record.stages
            )
            if action == "jobs-cancel":
                text += (
                    "\nCancellation requested if active; reconcile interrupted work when stopped."
                )
            log = _log_tail(directory, record)
        except (OSError, ValueError, SubprocessError) as error:
            text, log = str(error), ""
            record = None
        self.app.call_from_thread(self._show, revision, text, log, action != "show", record)

    def _show(
        self,
        revision: int,
        text: str,
        log: str,
        mutation: bool,
        record: JobRecord | None,
    ) -> None:
        if not self.is_mounted or revision != self._revision:
            return
        self._observing = False
        self._retry_record = record if record and record.state in {"failed", "cancelled"} else None
        self._update_job_actions()
        if mutation:
            self._set_busy(False)
        self._display(text, log)

    def _display(self, text: str, log: str) -> None:
        self.query_one("#jobs-status", Static).update(text)
        if log != self._log:
            self._log = log
            replace_log_tail(self.query_one("#jobs-log", RichLog), log)
