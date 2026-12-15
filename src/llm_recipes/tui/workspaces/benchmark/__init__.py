"""Review a provider workload or its optional local tool installation."""

from collections.abc import Callable
from functools import partial
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Select, Static

from llm_recipes.application.benchmarking import INSTALL, Descriptor, Preset
from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import Request, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands

from .selection import Selection, candidates, guard_install


class Benchmark(Inspection[tuple[Row, ...]]):
    BINDINGS = bindings("benchmark")
    AUTO_FOCUS = "#benchmark-provider"

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        service: Performance,
        snapshot: Snapshot,
        row: Row,
    ) -> None:
        super().__init__(
            "benchmark",
            reads,
            snapshot.offline,
            partial(candidates, service, snapshot, row),
            self.show_candidates,
        )
        self.commands = commands
        self.service = service
        self.snapshot = snapshot
        self.row = row
        self.instances: tuple[Row, ...] | None = None
        self.descriptor: Descriptor | None = None
        self.provider = Select[Descriptor](
            [(Text(plain(f"Provider: {p.name} {p.version}")), p) for p in service.providers],
            allow_blank=not service.providers,
            compact=True,
            id="benchmark-provider",
        )
        self.preset = Select[Preset](
            [], prompt="Choose preset", compact=True, id="benchmark-preset"
        )
        self.target = Select[Row | str](
            [],
            prompt="Choose an idle match or temporary GPU service",
            compact=True,
            id="benchmark-target",
        )
        self.target.display = snapshot.scope == Workspace.PROFILES
        self.tool = Static("Missing tool? Ctrl+T: review optional installation from local wheels.")
        self.path = Input(placeholder="Absolute wheel directory", id="benchmark-path", compact=True)
        self.tool.display = self.path.display = False

    def compose(self) -> ComposeResult:
        title = f"Benchmark / {self.row.label} / revision {self.row.revision}"
        with Vertical(classes="dialog"):
            yield Static(Text(plain(title)), classes="title")
            with VerticalScroll():
                yield self.provider
                yield self.preset
                yield self.target
                yield self.body
                yield self.tool
                yield self.path
            yield self.bar

    def on_mount(self) -> None:
        # The dialog gives full-page lists 1fr; dropdowns need their content height.
        for control in (self.provider, self.preset, self.target):
            control.query_one(OptionList).styles.height = "auto"

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        self.instances = None
        # Keep the focused selector mounted across Help. No selection is actionable
        # until show_candidates checks it against the fresh instance list.
        self.target.disabled = not self.target.has_focus
        self.present("Checking ready, idle instances…", "Checking selection")
        super().reload(manual=manual)

    def show_candidates(self, instances: tuple[Row, ...]) -> None:
        self.instances = instances
        if self.target.display:
            selected = self.target.value
            choices: list[tuple[Text, Row | str]] = [
                (Text(plain(f"Borrow {item.summary} / {item.key[:12]}")), item)
                for item in instances
            ]
            choices.append((Text("Temporary GPU service / start and teardown"), "temporary"))
            self.target.set_options(choices)
            if selected == "temporary" or selected in instances:
                self.target.value = selected
            self.target.disabled = False
        self.update_choices()

    def on_select_changed(self) -> None:
        if self.active:
            self.update_choices()

    def update_choices(self) -> None:
        provider = self.provider.value
        if not isinstance(provider, Descriptor):
            self.present("No registered benchmark provider.", "Benchmark unavailable")
            return
        if self.descriptor != provider:
            self.descriptor = provider
            self.preset.set_options(
                [(Text(plain(f"Preset: {p.name}")), p) for p in provider.presets]
            )
            if provider.presets:
                self.preset.value = provider.presets[0]
        installable = provider.name == self.service.installable
        self.tool.display = self.path.display = installable
        if self.instances is None:
            return
        actions = ("install",) if installable else ()
        preset = self.preset.value
        if not isinstance(preset, Preset) or preset not in provider.presets:
            self.present("Select a supported preset.", "Check workload", actions=actions)
            return
        selection = self.selection(provider, preset)
        if selection:
            actions = ("run", *actions)
            scope = lifetime(selection)
        else:
            scope = "Choose a target. Only ready, idle instances of this revision qualify."
        self.present(
            f"{scope}\nPhases: {plain(', '.join(preset.phases))} / Duration: unknown\n"
            f"Load: {plain(preset.load)}",
            "No work submitted" if selection else "Choose a target",
            actions=actions,
        )

    def selection(self, provider: Descriptor, preset: Preset) -> Selection | None:
        if self.instances is None or preset not in provider.presets:
            return None
        if self.snapshot.scope == Workspace.INSTANCES:
            return Selection(self.snapshot, self.row, provider, preset, self.row)
        target = self.target.value
        if target == "temporary":
            return Selection(self.snapshot, self.row, provider, preset, None)
        if isinstance(target, Row) and target in self.instances:
            return Selection(self.snapshot, self.row, provider, preset, target)
        return None

    def dispatch(self, item: Action) -> None:
        if item.context != "form":
            super().dispatch(item)
            return
        provider, preset = self.provider.value, self.preset.value
        if (
            not self.active
            or not item.availability(self.context)
            or isinstance(self.focused, OptionList)
            or not isinstance(provider, Descriptor)
            or self.instances is None
        ):
            return
        guard: Callable[[Review], None]
        if item.id == "benchmark.install" and provider.name == self.service.installable:
            path = self.path.value
            if not path.isprintable() or not Path(path).is_absolute():
                self.set_focus(self.path)
                self.message = "Enter an absolute path to local wheels"
                self.present_bar()
                return
            request = Request(INSTALL, path, offline=self.offline)
            guard = partial(guard_install, self.service.store, request, provider)
            subject = plain(f"Optional {provider.name} {provider.version} / local wheels: {path}")
        elif item.id == "benchmark.run" and isinstance(preset, Preset):
            selection = self.selection(provider, preset)
            if not selection:
                return
            request = selection.request()
            guard = selection.guard
            subject = lifetime(selection)
        else:
            return
        open_review(
            self,
            ReviewScreen(
                self.reads,
                self.commands,
                Target(self.service.store, request.target, self.row.revision),
                self.offline,
                partial(self.commands.operations.preview, request, self.snapshot),
                operation=request.operation,
                subject=subject,
                guard=guard,
            ),
        )


def lifetime(selection: Selection) -> str:
    if instance := selection.borrowed:
        model = dict(instance.details).get("served_id")
        return (
            f"Borrow {plain(instance.summary)} / Model: {plain(model)}\n"
            f"Instance {instance.key[:12]} stays running, including after cancellation."
        )
    service = dict(selection.row.details).get("service")
    return f"Temporary GPU service / Model: {plain(service)}\nBenchmark owns startup and teardown."
