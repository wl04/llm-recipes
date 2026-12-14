#!/usr/bin/env python3
"""Terminal dashboard for recipes, runtime builds, and instances."""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import ClassVar, Literal

import paths
from candidate_images_tui import CandidateImagesScreen
from candidate_tests_tui import CandidateTestScreen
from job_cleanup_tui import JobCleanupScreen
from job_progress_tui import OWNED_JOB_GROUP, JobRecorded, owned_jobs_active
from jobs_tui import JobKey, JobsScope, JobsView
from launcher import (
    ADAPTER_CAPABILITIES,
    LaunchOptions,
    Recipe,
    dashboard_url,
    discover_recipes,
    gpu_groups,
    instance_name,
    instances_command,
    lifecycle_command,
    parse_instances,
    prepare_start,
    refresh_sudo_ticket,
    resolve_launch_options,
    serving_guard,
    start_command,
    start_with_facts,
    validate_options,
)
from pinned_runtime_tui import PinnedJobDetailsScreen, PinnedRuntimeReviewScreen
from preparation_tui import PreparationJobsScreen, PreparationScreen
from radiance_gpu import radiance_device
from readiness import HostChecks, ReadinessReport, inspect_host, inspect_recipe, require_ready
from recipe_library import CatalogEntry, LibraryObservation, observe_library, save_membership
from recipe_library_tui import RecipeLibraryScreen
from removal_tui import RemovalScreen
from rich.text import Text
from runtime_build_jobs import BuildScope, runtime_build_prefix
from runtime_build_tui import RuntimeBuildReview, RuntimeBuildView, RuntimeJobsScreen
from runtime_candidate_device_tui import CandidateDeviceCheckScreen
from runtime_trial_run_tui import RuntimeTrialRunScreen
from terminal_output import STATUS_STYLES
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Link,
    OptionList,
    RichLog,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)
from textual.worker import Worker, WorkerState

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS = paths.data_home()
LOG_HISTORY = 500


def load_recipes() -> dict[str, Recipe]:
    """Discover launchable recipes from the repository."""
    return discover_recipes(ROOT / "recipes")


def _recipe_model_label(recipe: Recipe) -> str:
    try:
        lock = json.loads((recipe.directory / "config/models.lock.json").read_text())
        if not isinstance(lock, dict):
            return "Unavailable"
        model_id = lock.get("model_id")
        if isinstance(model_id, str) and model_id:
            return f"Optional: {model_id}" if recipe.adapter == "comfyui" else model_id
        if recipe.adapter == "tabbyapi":
            return str(lock["target"]["directory"])
        if recipe.adapter == "strata":
            first_shard = next(
                (
                    item["path"]
                    for item in lock["files"]
                    if re.search(r"-00001-of-\d{5}\.gguf$", item["path"])
                ),
                None,
            )
            if first_shard is None:
                return str(lock["repository"])
            source = Path(first_shard)
            return f"{lock['repository']} · {source.parent.name or source.name}"
        if recipe.adapter == "comfyui":
            return f"Optional: {lock['filename']}"
    except OSError, ValueError, KeyError, IndexError, TypeError:
        return "Unavailable"
    return "—"


def load_instances() -> list[dict[str, str]]:
    """List running managed instances; empty when Docker reports none."""
    listing = subprocess.run(
        noninteractive(instances_command()), check=False, capture_output=True, text=True, timeout=15
    )
    if listing.returncode != 0:
        raise RuntimeError(listing.stderr.strip() or "Docker instance listing failed")
    return parse_instances(listing.stdout)


def load_readiness(recipe: Recipe, host: HostChecks) -> ReadinessReport:
    """Keep complete observations for the selected recipe and data root."""
    return inspect_recipe(recipe, DEFAULT_MODELS, host=host)


def readiness_badge(report: ReadinessReport) -> Text:
    return Text(report.state, style=STATUS_STYLES.get(report.state, ""))


def noninteractive(command: list[str]) -> list[str]:
    """Prevent password prompts inside the dashboard."""
    return ["sudo", "-n", *command[1:]] if command[:2] == ["sudo", "docker"] else command


def execute(command: list[str]) -> int:
    """Capture command output so it cannot overwrite the dashboard."""
    result = subprocess.run(noninteractive(command), capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"Command exited with {result.returncode}")
    return result.returncode


async def start_log_process(instance: str) -> asyncio.subprocess.Process:
    """Follow logs without blocking the UI event loop."""
    return await asyncio.create_subprocess_exec(
        *noninteractive(lifecycle_command("logs", instance, follow=True)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


@dataclass(frozen=True)
class _RecipeObservation:
    report: ReadinessReport
    model: str


class ReadinessScreen(ModalScreen[None]):
    """A snapshot of every required and optional readiness observation."""

    CSS = """
    ReadinessScreen { align: center middle; }
    #readiness-frame { width: 95%; height: 90%; border: thick $panel; padding: 1 2; }
    #readiness-details { height: auto; }
    """
    BINDINGS: ClassVar = [("escape", "dismiss()", "Close")]

    def __init__(self, report: ReadinessReport, model: str) -> None:
        super().__init__()
        self.report = report
        self.model = model

    def compose(self) -> ComposeResult:
        report = self.report
        content = Text(f"{report.recipe}: {report.state}\n", style="bold")
        content.append(
            f"Model: {self.model}\nData root: {report.models}\nImage: {report.image}\n"
            f"Observed: {report.observed_at}\nHost observed: {report.host_observed_at}\n"
            f"Context: {report.context}  Draft: {report.draft}  Vision: {report.vision}\n",
            style="default",
        )
        for finding in report.findings:
            content.append(
                f"\n[{finding.status.upper()}] {finding.scope}/{finding.id}",
                style=STATUS_STYLES.get(finding.status, ""),
            )
            requirement = "required" if finding.required else "optional"
            content.append(f" ({requirement})\n{finding.detail}\n", style="default")
            if finding.actions:
                content.append(
                    "Separate actions: " + ", ".join(finding.actions) + "\n", style="default"
                )
        with VerticalScroll(id="readiness-frame"):
            yield Static(content, id="readiness-details", markup=False)


class LogStreamScreen(ModalScreen[None]):
    """Show bounded instance logs with a pauseable follow mode."""

    CSS = """
    LogStreamScreen { align: center middle; }
    #log-frame { width: 95%; height: 90%; border: round $panel; padding: 0 1; }
    #log-box { height: 1fr; }
    #log-status { height: auto; max-height: 3; }
    #log-actions { height: 1; }
    #log-actions Button { min-width: 0; margin-right: 1; }
    """
    BINDINGS: ClassVar = [("escape", "dismiss()", "Close")]

    def __init__(self, instance: str) -> None:
        super().__init__()
        self.instance = instance
        self._following = True
        self._received_output = False
        self._ended = False

    def compose(self) -> ComposeResult:
        with Vertical(id="log-frame"):
            yield Static(f"{self.instance} · Connecting to logs…", id="log-status", markup=False)
            yield RichLog(id="log-box", max_lines=LOG_HISTORY, min_width=8, wrap=True)
            with Horizontal(id="log-actions"):
                yield Button("Pause follow", id="log-follow", compact=True)
                yield Button("Close (Esc)", id="log-close", compact=True)

    def on_mount(self) -> None:
        self.stream_logs()

    @on(Button.Pressed, "#log-close")
    def _close(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#log-follow")
    def _toggle_follow(self, event: Button.Pressed) -> None:
        self._following = not self._following
        event.button.label = "Pause follow" if self._following else "Follow latest"
        log = self.query_one(RichLog)
        if self._following:
            log.scroll_end(animate=False, immediate=True, x_axis=False)
        else:
            log.scroll_to(y=log.scroll_y, animate=False, force=True)
        if not self._ended:
            self._show_follow_status()

    def _show_follow_status(self) -> None:
        if not self._following:
            self._status("Follow paused · new lines are still recorded")
        elif not self._received_output:
            self._status("Following · waiting for log output…")
        else:
            self._status("Following logs")

    def _status(self, message: str) -> None:
        if self.is_mounted:
            self.query_one("#log-status", Static).update(f"{self.instance} · {message}")

    @work(exclusive=True)
    async def stream_logs(self) -> None:
        try:
            process = await start_log_process(self.instance)
        except (OSError, RuntimeError) as error:
            self._ended = True
            self._status(f"Could not open logs: {error}")
            return
        try:
            if process.stdout is None:
                raise RuntimeError("Log process did not provide a stream.")
            self._show_follow_status()
            log = self.query_one(RichLog)
            while line := await process.stdout.readline():
                if not self._received_output:
                    self._received_output = True
                    self._show_follow_status()
                log.write(Text(line.decode(errors="replace").rstrip()), scroll_end=self._following)
            code = await process.wait()
        except (OSError, ValueError, RuntimeError) as error:
            self._ended = True
            self._status(f"Could not read logs: {error}")
        else:
            self._ended = True
            message = "Log stream ended" if code == 0 else f"Log stream failed (exit code {code})"
            self._status(message)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await asyncio.wait_for(process.wait(), timeout=2)


def launch_recipe(recipe: Recipe, options: LaunchOptions) -> str | None:
    """Start a detached instance and return any launch metadata warning."""
    warnings: list[str] = []
    require_ready(recipe, options)
    with serving_guard(recipe, options.models):
        selected = load_recipes().get(recipe.name)
        if selected is None or selected != recipe:
            raise ValueError(
                f"Selection changed for {recipe.name}; close the form, press r to refresh, "
                "and reopen it"
            )
        require_ready(selected, options)
        device = radiance_device() if selected.adapter == "radiance" else None
        command = start_command(
            selected,
            options,
            groups=[] if device else gpu_groups(),
            radiance_gpu=device,
            uid=os.getuid(),
            gid=os.getgid(),
            warn=warnings.append,
        )
        prepare_start(selected, options)
        status, warning = start_with_facts(selected, options, command, execute, interactive=False)
    if status:
        raise RuntimeError(warning or f"Docker start exited with {status}")
    if warning:
        warnings.append(warning)
    return "\n".join(warnings) or None


class ContextField(Vertical):
    """Editable context size with an attached preset menu."""

    FOCUS_ON_CLICK = False
    PRESETS = range(32768, 262145, 32768)
    DEFAULT_CSS = """
    ContextField { width: 1fr; height: auto; }
    ContextField Horizontal { height: 1; background: $surface; }
    ContextField #context-arrow { width: 3; text-align: center; pointer: pointer; }
    ContextField #context-presets {
        display: none; height: auto; max-height: 12;
        overlay: screen; constrain: none inside; border: tall $border-blurred;
    }
    """

    def __init__(self, value: int) -> None:
        super().__init__()
        self.editor = Input(str(value), type="integer", id="launch-context", compact=True)
        self.arrow = Static("▼", id="context-arrow")
        self.menu = OptionList(
            *(f"{tokens:,}" for tokens in self.PRESETS), id="context-presets", compact=True
        )

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield self.editor
            yield self.arrow
        yield self.menu

    @on(Input.Submitted, "#launch-context")
    @on(events.Click, "#context-arrow")
    def toggle_presets(self) -> None:
        if self.menu.display:
            self.editor.focus()
            return
        # Keep an arrow click from moving focus to the surrounding scroll view.
        self.can_focus = True
        self.menu.display = True
        self.arrow.update("▲")
        self.menu.highlighted = next(
            (i for i, tokens in enumerate(self.PRESETS) if str(tokens) == self.editor.value), 0
        )
        self.menu.focus(scroll_visible=False)

    def on_key(self, event: events.Key) -> None:
        if self.editor.has_focus and event.key == "down":
            self.toggle_presets()
        elif self.menu.has_focus and event.key == "escape":
            self.editor.focus()
        else:
            return
        event.stop()
        event.prevent_default()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.editor.value = str(self.PRESETS[event.option_index])
        self.editor.focus()

    @on(events.DescendantBlur, "#context-presets")
    def close_presets(self) -> None:
        self.can_focus = False
        self.menu.display = False
        self.arrow.update("▼")


class LaunchScreen(ModalScreen[tuple[LaunchOptions, str | None]]):
    """Edit the options for one launch."""

    AUTO_FOCUS = "#launch-start"
    BINDINGS: ClassVar = [("escape", "cancel", "Cancel")]
    CSS = """
    LaunchScreen { align: center middle; }
    #launch-dialog {
        width: 96%;
        max-width: 80;
        height: auto;
        max-height: 96%;
        padding: 0 1;
        border: round $accent;
        background: $surface;
    }
    #launch-title { height: auto; text-style: bold; }
    #launch-fields { height: auto; max-height: 18; }
    .launch-row { height: auto; align-vertical: middle; }
    .launch-row Label { width: 17; }
    .launch-row Input, .launch-row Select { width: 1fr; }
    #launch-preview, #launch-error { height: auto; }
    #launch-error { color: $error; }
    #launch-buttons { height: 3; }
    #launch-buttons Button { min-width: 8; margin-right: 1; }
    """

    def __init__(self, recipe: Recipe, models: Path) -> None:
        super().__init__()
        self.recipe = recipe
        self.models = models.expanduser().resolve()
        self._starting = False

    def compose(self) -> ComposeResult:
        recipe = self.recipe
        capabilities = ADAPTER_CAPABILITIES[recipe.adapter]
        vision_labels = {"off": "Off", "on": "GPU", "cpu": "CPU"}
        with Vertical(id="launch-dialog"):
            yield Static(f"Configure launch: {recipe.name}", id="launch-title", markup=False)
            with VerticalScroll(id="launch-fields"):
                with Horizontal(classes="launch-row"):
                    yield Label("Instance name")
                    yield Input(recipe.name, id="launch-name", compact=True)
                if capabilities.llm_options:
                    with Horizontal(classes="launch-row"):
                        yield Label("Context tokens")
                        yield ContextField(recipe.context)
                if len(capabilities.draft_modes) > 1:
                    with Horizontal(classes="launch-row"):
                        yield Label("Drafting")
                        yield Switch(recipe.draft == "on", id="launch-draft")
                if len(capabilities.vision_modes) > 1:
                    with Horizontal(classes="launch-row"):
                        yield Label("Vision")
                        yield Select(
                            [(vision_labels[value], value) for value in capabilities.vision_modes],
                            value=recipe.vision,
                            allow_blank=False,
                            id="launch-vision",
                            compact=True,
                        )
                with Horizontal(classes="launch-row"):
                    yield Label("Host port")
                    yield Input(str(recipe.port), type="integer", id="launch-port", compact=True)
                if capabilities.api_monitor:
                    yield Checkbox(
                        "Enable API request monitor", id="launch-api-monitor", compact=True
                    )
                yield Static("", id="launch-preview", markup=False)
                yield Static("", id="launch-error", markup=False)
            with Horizontal(id="launch-buttons"):
                yield Button("Start", variant="primary", id="launch-start")
                yield Button("Reset defaults", id="launch-reset")
                yield Button("Cancel", id="launch-cancel")

    def on_mount(self) -> None:
        self._update_preview()

    def _field(self, name: str) -> Input:
        return self.query_one(f"#launch-{name}", Input)

    def _number(self, field: str, label: str) -> int:
        try:
            return int(self._field(field).value)
        except ValueError as error:
            raise ValueError(f"{label} must be a whole number") from error

    def _options(self) -> LaunchOptions:
        name = instance_name(self._field("name").value.strip())
        capabilities = ADAPTER_CAPABILITIES[self.recipe.adapter]
        draft = vision = None
        context = None
        if capabilities.llm_options:
            context = self._number("context", "Context")
        if len(capabilities.draft_modes) > 1:
            draft = "on" if self.query_one("#launch-draft", Switch).value else "off"
        if len(capabilities.vision_modes) > 1:
            vision = str(self.query_one("#launch-vision", Select).value)
        options = resolve_launch_options(
            self.recipe,
            name=name,
            models=self.models,
            logs=paths.logs_dir(self.models, name),
            context=context,
            draft=draft,
            vision=vision,
            port=self._number("port", "Host port"),
            detached=True,
            api_monitor=capabilities.api_monitor
            and self.query_one("#launch-api-monitor", Checkbox).value,
        )
        validate_options(options, self.recipe.adapter)
        return options

    def _update_preview(self) -> None:
        selection = f"Data root: {self.models}\nRelease: {self.recipe.runtime}"
        try:
            options = self._options()
        except ValueError:
            text = f"{selection}\nEnter valid launch options to preview the address."
        else:
            address = (
                f"ComfyUI: {dashboard_url(self.recipe.adapter, options.port)}"
                if self.recipe.adapter == "comfyui"
                else f"API: http://127.0.0.1:{options.port}/v1"
            )
            text = f"{address}\n{selection}\nLogs: {options.logs}"
        self.query_one("#launch-preview", Static).update(text)

    def on_input_changed(self) -> None:
        self._update_preview()

    def action_cancel(self) -> None:
        if not self._starting:
            self.dismiss()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._starting:
            return
        if event.button.id == "launch-cancel":
            self.action_cancel()
        elif event.button.id == "launch-reset":
            recipe = self.recipe
            self._field("name").value = recipe.name
            self._field("port").value = str(recipe.port)
            capabilities = ADAPTER_CAPABILITIES[recipe.adapter]
            if capabilities.llm_options:
                self._field("context").value = str(recipe.context)
            if len(capabilities.draft_modes) > 1:
                self.query_one("#launch-draft", Switch).value = recipe.draft == "on"
            if len(capabilities.vision_modes) > 1:
                self.query_one("#launch-vision", Select).value = recipe.vision
            if capabilities.api_monitor:
                self.query_one("#launch-api-monitor", Checkbox).value = False
            self.query_one("#launch-error", Static).update("")
        elif event.button.id == "launch-start":
            error_box = self.query_one("#launch-error", Static)
            try:
                options = self._options()
            except ValueError as error:
                error_box.update(str(error))
                error_box.scroll_visible()
                return
            self._set_starting(True)
            error_box.update("Starting container…")
            error_box.scroll_visible()
            self._start(options)

    def _set_starting(self, starting: bool) -> None:
        self._starting = starting
        for widget in self.query("Input, Switch, Select, Checkbox, Button, ContextField"):
            widget.disabled = starting

    @work
    async def _start(self, options: LaunchOptions) -> None:
        try:
            warning = await asyncio.to_thread(launch_recipe, self.recipe, options)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            self._set_starting(False)
            self.query_one("#launch-start", Button).focus()
            error_box = self.query_one("#launch-error", Static)
            error_box.update(str(error))
            error_box.scroll_visible()
        else:
            self.dismiss((options, warning))


class DashboardMenu(ModalScreen[str | None]):
    """Show a short action list without changing the selected dashboard row."""

    BINDINGS: ClassVar = [("escape", "dismiss()", "Close")]
    CSS = """
    DashboardMenu { align: center middle; }
    #dashboard-menu { width: 94%; max-width: 64; height: auto; max-height: 94%;
                      border: round $accent; padding: 0 1; }
    #dashboard-menu Button { margin-top: 1; width: 100%; }
    """

    def __init__(self, title: str, options: tuple[tuple[str, str], ...], detail: str = "") -> None:
        super().__init__()
        self.menu_title = title
        self.options = options
        self.detail = detail

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dashboard-menu"):
            yield Static(self.menu_title, markup=False)
            if self.detail:
                yield Static(self.detail, markup=False)
            for action, label in self.options:
                yield Button(label, id=action, compact=True)
            yield Button("Close (Esc)", id="menu-close", compact=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None if event.button.id == "menu-close" else event.button.id)


class LlmRecipesApp(App[None]):
    """Keep recipe, runtime build, and instance operations separate."""

    CSS = """
    #recipe-table, #instance-table { height: 1fr; }
    #status { height: auto; min-height: 1; max-height: 3; }
    #dashboard-tabs { height: 1fr; }
    Footer { dock: none; }
    #library-actions { height: 1; }
    #library-actions Button { min-width: 0; margin-right: 1; }
    #recipe-actions, #instance-actions { height: 1; }
    #recipe-actions Button, #instance-actions Button {
        min-width: 0; margin-right: 1;
    }
    #recipe-summary, #instance-observation { height: auto; max-height: 3; }
    """
    BINDINGS: ClassVar = [
        Binding("s", "start_selected", "Configure launch", show=False),
        Binding("d", "show_readiness", "Readiness details", show=False),
        Binding("p", "prepare_selected", "Prepare", show=False),
        Binding("j", "show_jobs", "Jobs", show=False),
        Binding("escape", "leave_jobs", "Back", show=False),
        Binding("R", "remove_selected", "Remove recipe", show=False),
        Binding("c", "clean_selected", "Clean artifacts", show=False),
        Binding("x", "stop_selected", "Stop instance", show=False),
        Binding("l", "show_logs", "Show logs", show=False),
        Binding("?", "show_help", "Help"),
        Binding("r", "refresh_all", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._recipes: dict[str, Recipe] = {}
        try:
            self._prefix = runtime_build_prefix(ROOT)
        except OSError, ValueError, RuntimeError:
            self._prefix = paths.runtime_prefix().expanduser().resolve()
        self._catalog_directory = ROOT / "recipes"
        self._library_entries: dict[str, CatalogEntry] = {}
        self._before_jobs = "recipes"
        self._return_focus: Widget | None = None
        self._instance_recipes: dict[str, Recipe] = {}
        self._recipe_generation = 0
        self._readiness_reports: dict[str, _RecipeObservation] = {}
        self._readiness_errors: dict[str, str] = {}
        self._instance_to_select: str | None = None
        self._instance_listing_error = ""
        self._instance_generation = 0
        self._instance_worker: Worker[None] | None = None
        self._instances_observed = False
        self._recipe_catalog_status = "Reading My recipes…"
        self._recipe_action: Literal["launch", "prepare", "details", "refresh"] = "details"

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="dashboard-tabs") as tabs:
            with TabPane("Recipes", id="recipes"):
                yield DataTable(id="recipe-table")
                yield Static("Reading My recipes…", id="recipe-summary", markup=False)
                with Horizontal(id="library-actions"):
                    yield Button(
                        "Add recipes", id="recipe-library", compact=True, classes="dashboard-action"
                    )
                with Horizontal(id="recipe-actions"):
                    yield Button(
                        "",
                        id="recipe-primary",
                        classes="dashboard-action",
                        variant="primary",
                        compact=True,
                    )
                    yield Button(
                        "Readiness", id="recipe-readiness", classes="dashboard-action", compact=True
                    )
                    yield Button("More", id="recipe-more", classes="dashboard-action", compact=True)
            with TabPane("Instances", id="instances"):
                yield DataTable(id="instance-table")
                yield Static("Reading instances…", id="instance-observation", markup=False)
                with Horizontal(id="instance-actions"):
                    yield Button(
                        "Logs",
                        id="instance-logs",
                        classes="dashboard-action",
                        variant="primary",
                        compact=True,
                    )
                    yield Button(
                        "Stop", id="instance-stop", classes="dashboard-action", compact=True
                    )
                yield Link("", id="instance-dashboard")
            with TabPane("Runtimes", id="runtimes"):
                runtime = RuntimeBuildView(
                    ROOT,
                    tabs,
                    open_build_job=self._open_build_job,
                    on_scope=self._set_jobs_checkout,
                    members=lambda: tuple(self._recipes.values()),
                    inventory_prefix=self._prefix,
                    open_pinned_job=self._open_pinned_job,
                    test_existing=self._test_existing,
                )
                yield runtime
            with TabPane("Jobs", id="dashboard-jobs"):
                scope = JobsScope(
                    runtime.prefix or self._prefix,
                    Path(runtime.checkout) if runtime.checkout else None,
                )
                yield JobsView(scope, on_build_closed=runtime.on_job_closed)
        yield Static("", id="status", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self._update_recipe_actions()
        self._update_dashboard_link()
        self.refresh_all()
        self.set_interval(10, self._tick)

    def on_app_focus(self, _event: events.AppFocus) -> None:
        if isinstance(self.screen, RuntimeBuildReview):
            # Let Textual restore focus before choosing a fallback.
            self.call_next(self.screen.focus_review)

    def _setup_tables(self) -> None:
        recipes = self.query_one("#recipe-table", DataTable)
        recipes.add_column("Readiness", key="readiness")
        recipes.add_columns("Name", "Service", "Effective release", "Port")
        instances = self.query_one("#instance-table", DataTable)
        instances.add_columns("Instance", "Recipe", "Status", "Ports")
        for table in (recipes, instances):
            table.cursor_type = "row"

    def _tick(self) -> None:
        worker = self._instance_worker
        if worker is None or worker.is_finished or worker.is_cancelled:
            self.load_instances()

    def action_refresh_all(self) -> None:
        if self.query_one(TabbedContent).active == "dashboard-jobs":
            self.query_one(JobsView).refresh_jobs()
        elif self.query_one(TabbedContent).active == "runtimes":
            self.query_one(RuntimeBuildView).refresh_inventory()
        else:
            self.refresh_all()

    def refresh_all(self) -> None:
        self._recipe_generation += 1
        self._reset_readiness()
        self.load_recipes(self._recipe_generation)
        self.load_instances()

    def _status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    @work(thread=True, exclusive=True, group="load_recipes")
    def load_recipes(self, generation: int) -> None:
        try:
            library = observe_library(self._catalog_directory, self._prefix)
            recipes = self.call_from_thread(self._apply_library, library, generation)
            if not recipes:
                return
            host = inspect_host()
        except (OSError, ValueError, RuntimeError) as error:
            self.call_from_thread(self._discovery_error, generation, str(error))
            return
        for recipe in recipes.values():
            self.call_from_thread(self._schedule_readiness, recipe, host, generation)

    def _apply_library(self, library: LibraryObservation, generation: int) -> dict[str, Recipe]:
        if generation != self._recipe_generation:
            return {}
        recipes = {
            name: entry.recipe
            for name, entry in library.entries.items()
            if entry.recipe is not None
        }
        self._fill_recipes(recipes, generation, library.entries)
        return recipes

    def _schedule_readiness(self, recipe: Recipe, host: HostChecks, generation: int) -> None:
        if generation == self._recipe_generation:
            self._check_readiness(recipe, host, generation)

    def _reset_readiness(self) -> None:
        self._readiness_reports.clear()
        self._readiness_errors.clear()
        table = self.query_one("#recipe-table", DataTable)
        for name in table.rows:
            if name.value in self._recipes:
                table.update_cell(name, "readiness", "checking…")
        self._update_recipe_actions()

    def _discovery_error(self, generation: int, message: str) -> None:
        if generation == self._recipe_generation:
            for name in self._recipes:
                self._apply_readiness(name, generation, None, message)
            self._status(f"Recipe inspection failed: {message}")
            self._recipe_catalog_status = f"Could not inspect recipes: {message}"
            self._update_recipe_actions()

    def _fill_recipes(
        self,
        recipes: dict[str, Recipe],
        generation: int | None = None,
        entries: dict[str, CatalogEntry] | None = None,
    ) -> None:
        if generation is None:
            self._recipe_generation += 1
        elif generation != self._recipe_generation:
            return
        self._recipes = recipes
        self.screen_stack[0].query_one(RuntimeBuildView).refresh_inventory()
        self._library_entries = (
            {name: CatalogEntry(recipe) for name, recipe in recipes.items()}
            if entries is None
            else entries
        )
        button = self.query_one("#recipe-library", Button)
        button.label = "Manage My recipes" if self._library_entries else "Add recipes"
        self._recipe_catalog_status = "My recipes is empty. Add recipes from the local catalog."
        self._reset_readiness()
        self._update_dashboard_link()
        table = self.query_one("#recipe-table", DataTable)
        selected = self._selected_name("#recipe-table")
        table.clear(columns=False)
        for name, entry in self._library_entries.items():
            recipe = entry.recipe
            table.add_row(
                "checking…" if recipe else "Unavailable",
                f"{name} · Archived" if entry.archived else name,
                recipe.adapter if recipe else "—",
                recipe.runtime if recipe else "—",
                str(recipe.port) if recipe else "—",
                key=name,
            )
        if selected is not None and selected in table.rows:
            table.move_cursor(row=table.get_row_index(selected))
        else:
            table.move_cursor(row=0, column=0)
        self._update_recipe_actions()

    @work(thread=True)
    def _check_readiness(self, recipe: Recipe, host: HostChecks, generation: int) -> None:
        try:
            report = load_readiness(recipe, host)
            model = _recipe_model_label(recipe)
        except Exception as error:  # noqa: BLE001 - retain the failed observation for this refresh
            self.call_from_thread(self._apply_readiness, recipe.name, generation, None, str(error))
        else:
            self.call_from_thread(
                self._apply_readiness, recipe.name, generation, report, model=model
            )

    def _apply_readiness(
        self,
        name: str,
        generation: int,
        report: ReadinessReport | None,
        error: str = "",
        *,
        model: str = "Unavailable",
    ) -> None:
        if generation != self._recipe_generation or name not in self._recipes:
            return
        table = self.query_one("#recipe-table", DataTable)
        if report is None:
            self._readiness_reports.pop(name, None)
            self._readiness_errors[name] = error
            table.update_cell(name, "readiness", Text("unknown", style=STATUS_STYLES["unknown"]))
            self._status(f"Readiness failed for {name}: {error}")
        else:
            self._readiness_errors.pop(name, None)
            self._readiness_reports[name] = _RecipeObservation(report, model)
            table.update_cell(name, "readiness", readiness_badge(report))
        if name == self._selected_name("#recipe-table"):
            self._update_recipe_actions()

    @on(DataTable.RowHighlighted, "#recipe-table")
    def _update_recipe_actions(self) -> None:
        name = self._selected_name("#recipe-table")
        table = self.query_one("#recipe-table", DataTable)
        actions = self.query_one("#recipe-actions", Horizontal)
        summary = self.query_one("#recipe-summary", Static)
        table.display = table.row_count > 0
        actions.display = name is not None
        if name is None:
            summary.update(self._recipe_catalog_status)
            return
        if (entry := self._library_entries.get(name)) is not None and entry.recipe is None:
            actions.display = False
            summary.update(f"{name} · Unavailable: {entry.reason}")
            return
        observation = self._readiness_reports.get(name)
        report = observation.report if observation else None
        primary = self.query_one("#recipe-primary", Button)
        if report is not None and report.ready:
            self._recipe_action = "launch"
            primary.label = "Configure launch"
        elif report is not None and report.state == "needs-preparation":
            self._recipe_action = "prepare"
            primary.label = "Prepare"
        elif name in self._readiness_errors:
            self._recipe_action = "refresh"
            primary.label = "Refresh readiness"
        else:
            self._recipe_action = "details"
            primary.label = "Readiness details"
        primary.disabled = report is None and self._recipe_action == "details"
        self.query_one("#recipe-readiness", Button).display = (
            report is not None and self._recipe_action != "details"
        )
        if report is not None:
            summary.update(f"{name} · {report.state.replace('-', ' ')}")
        elif name in self._readiness_errors:
            summary.update(f"Readiness unavailable: {self._readiness_errors[name]}")
        else:
            summary.update("Checking recipe readiness…")

    @on(DataTable.RowSelected, "#recipe-table")
    def _inspect_selected_recipe(self) -> None:
        self.action_show_readiness()

    def load_instances(self) -> None:
        self._instance_generation += 1
        self._instance_worker = self._observe_instances(self._instance_generation)

    @work(thread=True, exclusive=True, group="load_instances")
    def _observe_instances(self, generation: int) -> None:
        try:
            instances = load_instances()
            recipes: dict[str, Recipe] = {}
            for name in {record["recipe"] for record in instances}:
                try:
                    recipes.update(
                        discover_recipes(
                            self._catalog_directory, name=name, prefix=self._prefix, bounded=True
                        )
                    )
                except OSError, ValueError, RuntimeError:
                    # A missing definition does not hide the running instance.
                    continue
        except Exception as error:  # noqa: BLE001 - the Instances view reports worker failures
            self.call_from_thread(self._instance_listing_failed, generation, str(error))
            return
        self.call_from_thread(self._fill_instances, instances, generation, recipes)

    def _instance_listing_failed(self, generation: int, message: str) -> None:
        if generation == self._instance_generation:
            self._instance_listing_error = message
            self._update_dashboard_link()

    def _fill_instances(
        self,
        instances: list[dict[str, str]],
        generation: int | None = None,
        recipes: dict[str, Recipe] | None = None,
    ) -> None:
        if generation is not None and generation != self._instance_generation:
            return
        self._instances_observed = True
        if recipes is not None:
            self._instance_recipes = recipes
        self._instance_listing_error = ""
        table = self.query_one("#instance-table", DataTable)
        selected = self._selected_name("#instance-table")
        preferred = self._instance_to_select
        table.clear(columns=False)
        for record in instances:
            table.add_row(
                record["instance"],
                record["recipe"],
                record["status"],
                record["ports"],
                key=record["instance"],
            )
        if preferred is not None and preferred in table.rows:
            selected = preferred
            self._instance_to_select = None
        if selected is not None and selected in table.rows:
            table.move_cursor(row=table.get_row_index(selected))

        self._update_dashboard_link()

    @on(DataTable.RowHighlighted, "#instance-table")
    def _update_dashboard_link(self) -> None:
        table = self.query_one("#instance-table", DataTable)
        link = self.query_one("#instance-dashboard", Link)
        url = ""
        observation = self.query_one("#instance-observation", Static)
        table.display = table.row_count > 0
        self.query_one("#instance-actions", Horizontal).display = table.display
        self.query_one("#instance-stop", Button).disabled = bool(self._instance_listing_error)
        if self._instance_listing_error:
            context = "Last known instances may be stale. " if table.row_count else ""
            observation.update(
                f"Instance listing unavailable. {context}{self._instance_listing_error}"
            )
            observation.display = True
        elif not table.row_count:
            observation.update(
                "No running instances. Open Recipes to prepare or start one."
                if self._instances_observed
                else "Reading instances…"
            )
            observation.display = True
        else:
            observation.display = False
        if table.cursor_row < table.row_count:
            _, recipe_name, _, ports = table.get_row_at(table.cursor_row)
            name = str(recipe_name)
            recipe = self._instance_recipes.get(name) or self._recipes.get(name)
            if recipe is not None:
                mapping = re.search(
                    rf"(?:^|,\s*)127\.0\.0\.1:(\d+)->{recipe.port}/tcp(?:,|$)", str(ports)
                )
                if mapping:
                    url = dashboard_url(recipe.adapter, int(mapping[1]))
        link.url = url
        link.text = f"Open dashboard  {url}"
        link.display = bool(url)

    def _selected_name(self, selector: str) -> str | None:
        """Return the key of the focused row in the addressed table."""
        table = self.query_one(selector, DataTable)
        if table.cursor_row is None or table.cursor_row >= table.row_count:
            return None
        return table.ordered_rows[table.cursor_row].key.value

    @on(Button.Pressed, ".dashboard-action")
    def _handle_dashboard_button(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "recipe-library":
                screen = RecipeLibraryScreen(self._catalog_directory, self._prefix, DEFAULT_MODELS)
                self.push_screen(screen, partial(self._catalog_closed, screen))
            case "recipe-primary":
                self._use_recipe_primary_action()
            case "recipe-readiness":
                self.action_show_readiness()
            case "recipe-more":
                self._open_recipe_menu()
            case "instance-logs":
                self.action_show_logs()
            case "instance-stop":
                self.action_stop_selected()

    def _use_recipe_primary_action(self) -> None:
        match self._recipe_action:
            case "launch":
                self.action_start_selected()
            case "prepare":
                self.action_prepare_selected()
            case "refresh":
                self.refresh_all()
            case "details":
                self.action_show_readiness()

    def _catalog_closed(self, screen: RecipeLibraryScreen, changed: bool | None) -> None:
        if changed:
            self._library_closed(True)
        elif screen.cleanup_summary:
            self._operation_closed(screen.cleanup_summary)

    def _library_closed(self, changed: bool | None) -> None:
        if changed:
            self.refresh_all()
            self._status("My recipes saved.")

    def _open_recipe_menu(self) -> None:
        if (name := self._selected_name("#recipe-table")) is None:
            return
        options = (
            ("menu-prepare", "Prepare"),
            ("menu-launch", "Configure launch"),
            ("menu-clean", "Clean artifacts…"),
            ("menu-remove", "Remove recipe…"),
            ("menu-unlist", "Remove from My recipes"),
        )
        self.push_screen(DashboardMenu(name, options), partial(self._recipe_menu_closed, name))

    def _recipe_menu_closed(self, name: str, result: str | None) -> None:
        if result is None or self._selected_name("#recipe-table") != name:
            return
        match result:
            case "menu-prepare":
                self.action_prepare_selected()
            case "menu-launch":
                self.action_start_selected()
            case "menu-clean":
                self.action_clean_selected()
            case "menu-remove":
                self.action_remove_selected()
            case "menu-unlist":
                self._unlist_recipe(name)

    def _unlist_recipe(self, name: str) -> None:
        expected = tuple(sorted(self._library_entries))
        try:
            save_membership(
                self._prefix, (item for item in expected if item != name), expected=expected
            )
        except (OSError, ValueError) as error:
            self._status(str(error))
        else:
            self._library_closed(True)

    def action_show_help(self) -> None:
        if len(self.screen_stack) != 1:
            return
        help_text = (
            "Tab / Shift+Tab: move focus. Arrow keys: move within a list.\n"
            "Enter: open details or activate the focused control. Esc: go back.\n\n"
            "Recipes: d Readiness, p Prepare, s Configure launch, c Clean, R Remove.\n"
            "Instances: l Logs, x Stop.\n"
            "j Jobs from any tab. Esc returns from Jobs without cancelling. r Refresh, q Quit."
        )
        self.push_screen(DashboardMenu("Dashboard keys", (), help_text))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"show_jobs", "leave_jobs"} and isinstance(self.focused, Input):
            return False
        if (
            len(self.screen_stack) != 1
            and action != "quit"
            and any(
                isinstance(binding, Binding) and binding.action == action
                for binding in LlmRecipesApp.BINDINGS
            )
        ):
            return False
        return super().check_action(action, parameters)

    def action_show_readiness(self) -> None:
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is None:
            return
        observation = self._readiness_reports.get(name)
        if observation is None:
            entry = self._library_entries.get(name)
            reason = entry.reason if entry is not None else ""
            self._status(
                reason or self._readiness_errors.get(name, "Readiness inspection is in progress.")
            )
        else:
            self.push_screen(ReadinessScreen(observation.report, observation.model))

    def action_prepare_selected(self) -> None:
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is not None and (recipe := self._recipes.get(name)) is not None:
            self.push_screen(
                PreparationScreen(
                    recipe,
                    DEFAULT_MODELS,
                    auto_preview=True,
                    on_view_job=self._open_preparation_job,
                    prefix=self._prefix,
                ),
                self._operation_closed,
            )

    def _operation_closed(self, summary: str | None) -> None:
        if summary:
            self.refresh_all()
            self._status(summary)

    def action_show_jobs(self) -> None:
        tabs = self.query_one(TabbedContent)
        if tabs.active != "dashboard-jobs":
            self._before_jobs = tabs.active
            self._return_focus = self.focused
            tabs.active = "dashboard-jobs"
        else:
            self.query_one(JobsView).refresh_jobs()
        self.query_one("#jobs-history", DataTable).focus()

    def _test_existing(self, scope: BuildScope, family: str) -> None:
        self.push_screen(CandidateImagesScreen(scope, family))

    def _open_pinned_job(self, identifier: str) -> None:
        self.action_show_jobs()
        key = JobKey("pinned-runtime", self._prefix, None, identifier)
        self.query_one(JobsView).select_job(key)

    def action_leave_jobs(self) -> None:
        tabs = self.query_one(TabbedContent)
        if tabs.active == "dashboard-jobs":
            tabs.active = self._before_jobs
            previous, self._return_focus = self._return_focus, None
            if previous is not None and previous.is_mounted:
                previous.focus()
            else:
                pane = tabs.get_pane(self._before_jobs)
                if table := next(iter(pane.query(DataTable)), None):
                    table.focus()

    def _open_build_job(self, scope: BuildScope, identifier: str) -> None:
        jobs = self.query_one(JobsView)
        jobs.set_scope(JobsScope(scope.prefix, scope.checkout))
        self.action_show_jobs()
        jobs.select_job(JobKey("build", scope.prefix, scope.checkout, identifier))

    def _set_jobs_checkout(self, checkout: Path | None) -> None:
        try:
            jobs = self.query_one(JobsView)
        except NoMatches:
            return  # The runtime selector can mount before Jobs.
        jobs.set_scope(JobsScope(self._prefix, checkout))

    def _open_preparation_job(self, directory: Path) -> None:
        self.action_show_jobs()
        self.query_one(JobsView).select_job(
            JobKey("preparation", self._prefix, None, directory.name)
        )

    @on(JobRecorded)
    def _refresh_recorded_jobs(self) -> None:
        dashboard = self.screen_stack[0]
        if dashboard.query_one(TabbedContent).active == "dashboard-jobs":
            dashboard.query_one(JobsView).refresh_jobs()
        else:
            dashboard.query_one(RuntimeBuildView).refresh_inventory()

    @on(Worker.StateChanged)
    def _owned_job_finished(self, event: Worker.StateChanged) -> None:
        if event.worker.group == OWNED_JOB_GROUP and event.state in {
            WorkerState.SUCCESS,
            WorkerState.ERROR,
        }:
            self.refresh_all()
            self._refresh_recorded_jobs()

    @on(TabbedContent.TabActivated, "#dashboard-tabs")
    def _jobs_tab_changed(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == "dashboard-jobs":
            self.query_one(JobsView).refresh_jobs()
        elif event.pane.id is not None:
            self._before_jobs = event.pane.id

    def action_remove_selected(self) -> None:
        self._removal_flow(clean=False)

    def action_clean_selected(self) -> None:
        self._removal_flow(clean=True)

    def _removal_flow(self, *, clean: bool) -> None:
        """Open the selected recipe's destructive flow; neither one acts without a preview."""
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is not None and (recipe := self._recipes.get(name)) is not None:
            self.push_screen(
                RemovalScreen(recipe, DEFAULT_MODELS, clean=clean), self._operation_closed
            )

    async def action_quit(self) -> None:
        for screen in reversed(self.screen_stack):
            if (
                isinstance(
                    screen,
                    (
                        PreparationScreen,
                        PreparationJobsScreen,
                        RemovalScreen,
                        RuntimeJobsScreen,
                        RuntimeTrialRunScreen,
                        JobCleanupScreen,
                        CandidateTestScreen,
                        CandidateDeviceCheckScreen,
                        PinnedRuntimeReviewScreen,
                        PinnedJobDetailsScreen,
                    ),
                )
                and screen.busy
            ):
                screen.action_close()
                self.notify("Wait for the active operation before quitting.", severity="warning")
                return
        if owned_jobs_active(self):
            self.screen_stack[0].query_one("#status", Static).update(
                "A dashboard job is still running. Use Jobs to monitor it."
            )
            return
        await super().action_quit()

    def action_start_selected(self) -> None:
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is not None and (recipe := self._recipes.get(name)) is not None:
            self.push_screen(
                LaunchScreen(recipe, DEFAULT_MODELS), partial(self._launch_finished, recipe.adapter)
            )

    def _launch_finished(
        self, adapter: str, result: tuple[LaunchOptions, str | None] | None
    ) -> None:
        if result is None:
            return
        options, warning = result
        address = (
            f"ComfyUI: {dashboard_url(adapter, options.port)}"
            if adapter == "comfyui"
            else f"Model loading: http://127.0.0.1:{options.port}/v1"
        )
        message = f"Started {options.name}\n{address}"
        if warning:
            message += f" · {warning}"
        self._status(message)
        self._instance_to_select = options.name
        self.query_one(TabbedContent).active = "instances"
        self.query_one("#instance-table", DataTable).focus()
        self.load_instances()

    def action_stop_selected(self) -> None:
        if self.query_one(TabbedContent).active != "instances" or self._instance_listing_error:
            return
        name = self._selected_name("#instance-table")
        if name is not None:
            self.stop_instance(name)

    @work(thread=True, exclusive=True, group="stop_instance")
    def stop_instance(self, name: str) -> None:
        try:
            status = execute(lifecycle_command("stop", name))
        except (OSError, RuntimeError) as error:
            self.call_from_thread(self._status, f"Stop {name} failed: {error}")
            return
        result = f"Stopped {name}" if status == 0 else f"Stop {name} exited with {status}"
        self.call_from_thread(self._status, result)
        self.call_from_thread(self.load_instances)

    @on(DataTable.RowSelected, "#instance-table")
    def _open_selected_instance_logs(self) -> None:
        self.action_show_logs()

    def action_show_logs(self) -> None:
        if self.query_one(TabbedContent).active != "instances":
            return
        name = self._selected_name("#instance-table")
        if name is not None:
            self.push_screen(LogStreamScreen(name))


def main() -> int:
    try:
        refresh_sudo_ticket()
    except (OSError, ValueError) as error:
        print(f"tui: {error}", file=sys.stderr)
        return 1
    LlmRecipesApp().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
