#!/usr/bin/env python3
"""Terminal dashboard for recipes, runtime builds, and instances."""

import asyncio
import json
import os
import re
import subprocess
import sys
from collections import deque
from functools import partial
from pathlib import Path
from typing import ClassVar

import paths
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
from preparation_tui import PreparationJobsScreen, PreparationScreen
from radiance_gpu import radiance_device
from readiness import HostChecks, ReadinessReport, inspect_host, inspect_recipe, require_ready
from removal_tui import RemovalScreen
from rich.text import Text
from runtime_build_tui import RuntimeBuildView, RuntimeJobsScreen
from terminal_output import STATUS_STYLES
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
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
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)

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


class ReadinessScreen(ModalScreen[None]):
    """A snapshot of every required and optional readiness observation."""

    CSS = """
    ReadinessScreen { align: center middle; }
    #readiness-frame { width: 95%; height: 90%; border: thick $panel; padding: 1 2; }
    #readiness-details { height: auto; }
    """
    BINDINGS: ClassVar = [("escape", "dismiss()", "Close")]

    def __init__(self, report: ReadinessReport) -> None:
        super().__init__()
        self.report = report

    def compose(self) -> ComposeResult:
        report = self.report
        content = Text(f"{report.recipe}: {report.state}\n", style="bold")
        content.append(
            f"Data root: {report.models}\nImage: {report.image}\n"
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
    """Live instance log output; closes on Escape."""

    CSS = """
    LogStreamScreen { align: center middle; }
    #log-frame { width: 95%; height: 90%; border: thick $panel; }
    #log-box { height: 1fr; }
    """
    BINDINGS: ClassVar = [("escape", "dismiss()", "Close")]

    def __init__(self, instance: str) -> None:
        super().__init__()
        self.instance = instance
        self._lines: deque[str] = deque(maxlen=LOG_HISTORY)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="log-frame"):
            yield Static("", id="log-box", markup=False)

    def on_mount(self) -> None:
        self.stream_logs()

    @work(exclusive=True)
    async def stream_logs(self) -> None:
        process = await start_log_process(self.instance)
        try:
            if process.stdout is None:
                return
            while line := await process.stdout.readline():
                self._lines.append(line.decode(errors="replace").rstrip())
                self._redraw()
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except TimeoutError:
                    process.kill()
                    await asyncio.wait_for(process.wait(), timeout=2)
            else:
                await process.wait()

    def _redraw(self) -> None:
        self.query_one("#log-box", Static).update("\n".join(self._lines))
        self.query_one("#log-frame", VerticalScroll).scroll_end(animate=False)

    def on_unmount(self) -> None:
        self.workers.cancel_all()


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


class LlmRecipesApp(App[None]):
    """Keep recipe, runtime build, and instance operations separate."""

    CSS = """
    #instance-table { height: 1fr; }
    #status { height: auto; min-height: 1; max-height: 3; dock: bottom; }
    """
    BINDINGS: ClassVar = [
        ("s", "start_selected", "Configure launch"),
        ("d", "show_readiness", "Readiness details"),
        ("p", "prepare_selected", "Prepare"),
        ("j", "show_jobs", "Jobs"),
        ("R", "remove_selected", "Remove recipe"),
        ("c", "clean_selected", "Clean artifacts"),
        ("x", "stop_selected", "Stop instance"),
        ("l", "show_logs", "Show logs"),
        ("r", "refresh_all", "Refresh"),
        ("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._recipes: dict[str, Recipe] = {}
        self._recipe_generation = 0
        self._readiness_reports: dict[str, ReadinessReport] = {}
        self._readiness_errors: dict[str, str] = {}
        self._instance_to_select: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="status", markup=False)
        with TabbedContent() as tabs:
            with TabPane("Recipes", id="recipes"):
                yield DataTable(id="recipe-table")
            with TabPane("Runtimes", id="runtimes"):
                yield RuntimeBuildView(ROOT, tabs)
            with TabPane("Instances", id="instances"):
                yield DataTable(id="instance-table")
                yield Link("", id="instance-dashboard")
        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self.refresh_all()
        self.set_interval(10, self._tick)

    def _setup_tables(self) -> None:
        recipes = self.query_one("#recipe-table", DataTable)
        recipes.add_columns("Recipe", "Service", "Model", "Effective release", "Port")
        recipes.add_column("Readiness", key="readiness")
        instances = self.query_one("#instance-table", DataTable)
        instances.add_columns("Instance", "Recipe", "Status", "Ports")
        for table in (recipes, instances):
            table.cursor_type = "row"

    def _tick(self) -> None:
        self.load_instances()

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
            recipes = load_recipes()
            self.call_from_thread(self._fill_recipes, recipes, generation)
            if not recipes:
                return
            host = inspect_host()
        except Exception as error:  # noqa: BLE001 - the status bar reports worker failures
            self.call_from_thread(self._discovery_error, generation, str(error))
            return
        for recipe in recipes.values():
            self.call_from_thread(self._check_readiness, recipe, host, generation)

    def _reset_readiness(self) -> None:
        self._readiness_reports.clear()
        self._readiness_errors.clear()
        table = self.query_one("#recipe-table", DataTable)
        for name in table.rows:
            table.update_cell(name, "readiness", "checking…")

    def _discovery_error(self, generation: int, message: str) -> None:
        if generation == self._recipe_generation:
            for name in self._recipes:
                self._apply_readiness(name, generation, None, message)
            self._status(f"Recipe inspection failed: {message}")

    def _fill_recipes(self, recipes: dict[str, Recipe], generation: int | None = None) -> None:
        if generation is None:
            self._recipe_generation += 1
        elif generation != self._recipe_generation:
            return
        self._recipes = recipes
        self._reset_readiness()
        self._update_dashboard_link()
        table = self.query_one("#recipe-table", DataTable)
        selected = table.cursor_row
        table.clear(columns=False)
        for recipe in recipes.values():
            table.add_row(
                recipe.name,
                recipe.adapter,
                _recipe_model_label(recipe),
                recipe.runtime,
                str(recipe.port),
                "checking…",
                key=recipe.name,
            )
        if selected is not None and selected < table.row_count:
            table.move_cursor(row=selected)

    @work(thread=True)
    def _check_readiness(self, recipe: Recipe, host: HostChecks, generation: int) -> None:
        try:
            report = load_readiness(recipe, host)
        except Exception as error:  # noqa: BLE001 - retain the failed observation for this refresh
            self.call_from_thread(self._apply_readiness, recipe.name, generation, None, str(error))
        else:
            self.call_from_thread(self._apply_readiness, recipe.name, generation, report)

    def _apply_readiness(
        self, name: str, generation: int, report: ReadinessReport | None, error: str = ""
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
            self._readiness_reports[name] = report
            table.update_cell(name, "readiness", readiness_badge(report))

    @work(thread=True, exclusive=True, group="load_instances")
    def load_instances(self) -> None:
        try:
            instances = load_instances()
        except Exception as error:  # noqa: BLE001 - the status bar reports worker failures
            self.call_from_thread(self._status, f"Instance listing failed: {error}")
            return
        self.call_from_thread(self._fill_instances, instances)

    def _fill_instances(self, instances: list[dict[str, str]]) -> None:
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
        if table.cursor_row < table.row_count:
            _, recipe_name, _, ports = table.get_row_at(table.cursor_row)
            recipe = self._recipes.get(str(recipe_name))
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

    def action_show_readiness(self) -> None:
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is None:
            return
        report = self._readiness_reports.get(name)
        if report is None:
            self._status(self._readiness_errors.get(name, "Readiness inspection is in progress."))
        else:
            self.push_screen(ReadinessScreen(report))

    def action_prepare_selected(self) -> None:
        if self.query_one(TabbedContent).active != "recipes":
            return
        name = self._selected_name("#recipe-table")
        if name is not None and (recipe := self._recipes.get(name)) is not None:
            self.push_screen(PreparationScreen(recipe, DEFAULT_MODELS), self._preparation_closed)

    def _preparation_closed(self, summary: str | None) -> None:
        if summary:
            self.refresh_all()
            self._status(summary)

    def action_show_jobs(self) -> None:
        match self.query_one(TabbedContent).active:
            case "recipes":
                self.push_screen(PreparationJobsScreen())
            case "runtimes":
                self.query_one(RuntimeBuildView).show_jobs()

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
                RemovalScreen(recipe, DEFAULT_MODELS, clean=clean), self._removal_closed
            )

    def _removal_closed(self, summary: str | None) -> None:
        if summary:
            self.refresh_all()
            self._status(summary)

    async def action_quit(self) -> None:
        if (
            isinstance(
                self.screen,
                (PreparationScreen, PreparationJobsScreen, RemovalScreen, RuntimeJobsScreen),
            )
            and self.screen.busy
        ):
            self.screen.action_close()
            return
        if self.screen_stack[0].query_one(RuntimeBuildView).building:
            self.screen_stack[0].query_one("#status", Static).update(
                "A runtime build is still running. Use Runtime jobs to monitor or cancel it."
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
        if self.query_one(TabbedContent).active != "instances":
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
