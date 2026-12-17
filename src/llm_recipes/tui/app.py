"""Textual launcher shell for immutable workspace observations."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib.resources import files
from typing import ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, Static, TabbedContent, TabPane

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import (
    Instances,
    Job,
    Observations,
    Operations,
    Request,
    Row,
    Snapshot,
    Workspace,
)
from llm_recipes.application.profiles.workspace import ProfileWorkspace, Welcome
from llm_recipes.application.removal import Inventory
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.components.inventory import InventoryTable, Target, details
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.components.summary import summary
from llm_recipes.tui.diagnostics.view import Diagnostics
from llm_recipes.tui.navigation.dialogs import (
    Dialog,
    ResizeGuard,
    Result,
    help_options,
    option,
    undersized,
)
from llm_recipes.tui.navigation.registry import Action, Context, Placement, lookup, owned, validate
from llm_recipes.tui.observations.inspection import Inspection
from llm_recipes.tui.observations.inventory import Selection
from llm_recipes.tui.observations.reads import Reads, active_inventory
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.workspace import InstanceWorkspace
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.profiles.launch import ProfileDetails, guard_preparation
from llm_recipes.tui.workspaces.profiles.presentation import introductory
from llm_recipes.tui.workspaces.resources import Resources

WIDTHS = [(0, "-compact"), (120, "-wide")]
HEIGHTS = [(0, "-short"), (26, "-tall")]


@dataclass(frozen=True, slots=True)
class Origin:
    source: Workspace
    target: Target | None
    filter_text: str
    scroll: float
    focus: Widget | None
    destination: str


class LauncherApp(App[None], inherit_bindings=False):
    """Browse local inventories, review work and inspect explicitly selected jobs."""

    ENABLE_COMMAND_PALETTE = False
    CSS = files("llm_recipes").joinpath("tui/styles/shell.tcss").read_text(encoding="utf-8")
    HORIZONTAL_BREAKPOINTS: list[tuple[int, str]] | None = WIDTHS
    VERTICAL_BREAKPOINTS: list[tuple[int, str]] | None = HEIGHTS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(item.binding, f"invoke('{item.id}')", item.label, show=False)
        for item in owned("shell")
        if item.binding and item.binding != "enter"
    ]

    def __init__(
        self,
        observations: Observations,
        *,
        operations: Operations | None = None,
        instances: Instances | None = None,
        profiles: ProfileWorkspace | None = None,
        runtimes: RuntimeWorkspace | None = None,
        performance: Performance | None = None,
        cleanup: Inventory | None = None,
        authenticate: Callable[[], None] | None = None,
        run_here: Callable[[Job], Job] | None = None,
    ) -> None:
        validate()
        super().__init__()
        self.observations = observations
        self.locate: Target | None = None
        self.welcome: Welcome | None = None
        self.reads = Reads(self, authenticate)
        self.commands = (
            JobCommands(
                operations,
                launches=(observations, instances) if instances else None,
                performance=performance,
                run_here=run_here,
            )
            if operations
            else None
        )
        self.resources = (
            Resources(self.reads, self.commands, profiles, runtimes, cleanup)
            if self.commands and profiles and runtimes
            else None
        )
        self.instances = (
            InstanceWorkspace(self.reads, observations, instances, self.commands)
            if instances is not None or self.commands is not None
            else None
        )
        self.tabs = TabbedContent(initial="profiles")
        self.tables = {scope: InventoryTable(scope) for scope in Workspace}
        self.summaries = {scope: Static() for scope in Workspace}
        self.bar = ActionBar("shell")
        self.first_read = True

    def compose(self) -> ComposeResult:
        with self.tabs:
            for scope in Workspace:
                with TabPane(lookup(f"shell.{scope}").label, id=scope):
                    yield self.tables[scope]
                    with VerticalScroll(classes="summary"):
                        yield self.summaries[scope]
        yield self.bar

    def on_mount(self) -> None:
        self.reads.timer = self.set_interval(2, self.poll, pause=True)

    def session_job_active(self) -> bool:
        return self.commands is not None and self.commands.running_here is not None

    def on_unmount(self) -> None:
        self.reads.close()

    def poll(self) -> None:
        if self.reads.worker or undersized(self.size):
            return
        if isinstance(self.screen, Inspection) and self.screen.polling:
            self.screen.reload()
        elif self.context.owner == "shell" and active_inventory(self.table.snapshot):
            self.refresh_inventory(background=True)

    @property
    def table(self) -> InventoryTable:
        return self.tables[Workspace(self.tabs.active or "profiles")]

    @property
    def context(self) -> Context:
        if len(self.screen_stack) != 1 or undersized(self.size):
            return Context("covered")
        return self.inventory_context()

    def inventory_context(self) -> Context:
        table = self.table
        snapshot = table.snapshot
        row = table.selected
        actions = (
            row.actions
            if self.commands
            and snapshot
            and snapshot.scope == table.scope
            and snapshot.fresh
            and row
            else ()
        )
        instances = self.instances if table.scope == Workspace.INSTANCES else None
        return Context(
            "shell",
            table.reason,
            job_rows=table.scope == Workspace.JOBS and self.commands is not None,
            instance_rows=instances is not None,
            actions=(
                instances.actions(table)
                if instances
                else self.resources.actions(table)
                if self.resources
                else ()
            ),
            prepare=table.scope == Workspace.PROFILES and "prepare" in actions,
            build=table.scope == Workspace.RUNTIMES and "runtimes.build" in actions,
            interactive=(
                not table.loading
                and self.reads.authenticate is not None
                and snapshot is not None
                and snapshot.problem == Reason.INTERACTIVE
            ),
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "invoke":
            if isinstance(self.focused, Input):
                return False
            return lookup(str(parameters[0])).availability(self.context)
        return super().check_action(action, parameters)

    def on_resize(self) -> None:
        self.call_later(self.check_size)

    def check_size(self) -> None:
        if undersized(self.size):
            self.reads.stop()
            if not any(isinstance(screen, ResizeGuard) for screen in self.screen_stack):
                self.push_screen(ResizeGuard(quit_blocked=self.session_job_active))
            return
        if isinstance(self.screen, Dialog) and self.screen.compact_quit:
            self.screen.dismiss()
        if isinstance(self.screen, ResizeGuard):
            self.screen.dismiss()
            if isinstance(self.screen, Inspection):
                self.screen.reload()
            elif self.context.owner == "shell" or self.screen.id == "details":
                self.refresh_inventory()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == self.tabs.active and self.context.owner == "shell":
            self.refresh_inventory()

    def refresh_inventory(self, *, manual: bool = False, background: bool = False) -> None:
        table = self.table
        screen = self.screen
        selection = Selection.capture(table)
        focus = self.focused
        if not background:
            # Disabling a focused action otherwise transfers Enter to its neighbour.
            if isinstance(focus, ActionButton) and (
                focus.item.requires_row or focus.item.context == "interactive-required"
            ):
                self.set_focus(table)
            table.loading = True
            self.present()

        def read() -> tuple[Snapshot, Welcome | None]:
            snapshot = selection.read(self.observations)
            welcome = None
            if (
                self.resources
                and snapshot.scope == Workspace.PROFILES
                and snapshot.fresh
                and not snapshot.rows
                and not snapshot.problem
            ):
                welcome = self.resources.profiles.welcome()
                if welcome and welcome.store != snapshot.store:
                    raise Problem(Reason.CHANGED, "Store changed")
            return snapshot, welcome

        def apply(result: tuple[Snapshot, Welcome | None] | Problem) -> None:
            if screen is not self.screen or table is not self.table or undersized(self.size):
                return
            if selection != Selection.capture(table):
                self.refresh_inventory(background=background)
                return
            snapshot, self.welcome = (
                (selection.failure(result), None) if isinstance(result, Problem) else result
            )
            table.observe(snapshot)
            if self.locate and not snapshot.problem and snapshot.fresh:
                target, self.locate = self.locate, None
                if snapshot.store == target.store:
                    for index, row in enumerate(table.visible_rows):
                        if row and row.key == target.key:
                            table.move_cursor(row=index)
                            break
            self.present()
            if self.context.owner == "shell":
                self.reads.schedule(active_inventory(snapshot))
                if self.first_read or self.focused is None:
                    self.set_focus(table)
                elif (
                    isinstance(focus, ActionButton)
                    and not focus.disabled
                    and self.focused is table
                    and not background
                ):
                    self.set_focus(focus)
                self.first_read = False

        self.reads.start(read, apply, manual=manual)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.table:
            self.present()

    def present(self) -> None:
        table = self.table
        body, message, tone = summary(table)
        if self.welcome and table.scope == Workspace.PROFILES and not table.loading:
            body = Text(introductory(self.welcome))
        self.summaries[table.scope].update(body)
        self.bar.present(self.inventory_context(), message, tone)
        if isinstance(self.screen, Dialog) and self.screen.view == "details":
            row = table.selected
            self.screen.body.update(Text(table.reason or (details(row) if row else "")))
        self.refresh_bindings()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        row = self.table.selected
        if event.data_table is self.table and row and event.row_key.value == row.key:
            for item in owned("shell"):
                if item.binding == "enter" and item.availability(self.context):
                    self.action_invoke(item.id)
                    return

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, ActionButton):
            self.action_invoke(event.button.item.id)

    def action_invoke(self, identifier: str) -> None:
        if self.check_action("invoke", (identifier,)) is not True:
            return
        item = lookup(identifier)
        if item.placement == Placement.TAB:
            if self.tabs.active == item.destination:
                self.table.focus()
                self.refresh_inventory()
            else:
                self.set_focus(None)
                self.tabs.active = item.destination
        elif item.command == "refresh":
            self.refresh_inventory(manual=True)
        elif item.command == "authenticate":
            selection = Selection.capture(self.table)
            error = self.reads.challenge()
            if selection == Selection.capture(self.table) and self.context.interactive:
                if error:
                    prefix = (
                        "Offline / " if selection.snapshot and selection.snapshot.offline else ""
                    )
                    self.bar.present(self.context, prefix + error, "failed")
                else:
                    self.refresh_inventory()
        else:
            self.open_dialog(item)

    def open_dialog(self, item: Action) -> None:
        table = self.table
        origin = Origin(
            table.scope,
            table.target,
            table.filter_text,
            table.scroll_y,
            self.focused,
            item.destination,
        )
        self.reads.stop()
        dialog: Dialog | None
        if item.destination == "diagnostics":
            dialog = Diagnostics(self.reads, self.observations, table)
        elif (
            item.id == "shell.details"
            and self.resources
            and table.scope == Workspace.PROFILES
            and table.snapshot
            and table.selected
            and ("start" in table.selected.actions or "preparation" in table.selected.actions)
        ):
            dialog = ProfileDetails(
                self.reads, self.resources.commands, table.snapshot, table.selected
            )
        elif item.scopes and self.resources and table.scope != Workspace.INSTANCES:
            dialog = self.resources.dialog(item, table)
            if not dialog:
                self.refresh_inventory()
                return
        elif (
            self.instances
            and (item.context in ("instance", "instance inventory") or item.scopes)
            and table.scope == Workspace.INSTANCES
            and (item.destination != "details")
        ):
            dialog = self.instances.dialog(item.id.removeprefix("shell."), table)
            if dialog is None:
                self.refresh_inventory()
                return
        elif item.destination == "job" and self.commands and table.target and table.snapshot:
            dialog = JobDetail(self.reads, self.commands, table.target, table.snapshot.offline)
        elif item.destination == "picker":
            if self.context.build and table.snapshot and table.selected and self.commands:
                self.choose_build(origin, table.snapshot, table.selected, self.commands)
            return
        elif item.destination == "review":
            snapshot, target, commands = table.snapshot, table.target, self.commands
            if not snapshot or not target or not commands or not self.context.prepare:
                return
            request = Request("prepare", target.key)
            dialog = ReviewScreen(
                self.reads,
                commands,
                target,
                snapshot.offline,
                lambda: commands.operations.preview(request, snapshot),
                guard=lambda review: guard_preparation(target, review),
            )
        elif item.destination == "more":
            choices = tuple(option(a, self.context) for a in self.bar.layout_result.overflow)
            dialog = Dialog("more", choices=choices)
        elif item.destination == "help":
            dialog = Dialog("help", choices=help_options(self.context))
        else:
            text = (
                details(table.selected)
                if item.requires_row and table.selected
                else table.filter_text
            )
            dialog = Dialog(item.destination, text=text, quit_blocked=self.session_job_active)
        self.push_screen(dialog, lambda result: self.restore(origin, result))

    def choose_build(
        self, origin: Origin, snapshot: Snapshot, family: Row, commands: JobCommands
    ) -> None:
        rows = tuple(
            Row(key, family.revision, label, "Registered", family.label)
            for key, label in family.releases
        )
        picker = ResourcePicker(replace(snapshot, rows=rows))

        def chosen(target: Target | None) -> None:
            if (
                not target
                or self.table.target != origin.target
                or not self.context.build
                or self.table.snapshot != snapshot
                or target.store != snapshot.store
                or target.revision != family.revision
                or target.key not in dict(family.releases)
            ):
                self.restore(origin, None)
                return
            request = Request("runtimes.build", target.key)
            review = ReviewScreen(
                self.reads,
                commands,
                target,
                snapshot.offline,
                lambda: commands.operations.preview(request, snapshot),
                operation=request.operation,
            )
            self.push_screen(review, lambda result: self.restore(origin, result))

        self.push_screen(picker, chosen)

    def restore(self, origin: Origin, result: Result | None) -> None:
        table = self.table
        if table.scope != origin.source or self.context.owner != "shell":
            return
        if result and result.action.id == "review.job" and self.commands and origin.target:
            target = Target(origin.target.store, result.value, "")
            offline = table.snapshot is None or table.snapshot.offline
            detail = JobDetail(self.reads, self.commands, target, offline)
            self.push_screen(detail, lambda result: self.restore(origin, result))
            return
        locate_actions = {"editor.save", "duplicate.confirm", "rename.confirm"}
        if result and result.action.id in locate_actions and table.snapshot:
            self.locate = Target(table.snapshot.store, result.value, "")
            table.filter_text = ""
        focus = origin.focus
        self.set_focus(table if focus and focus.disabled else focus, scroll_visible=False)
        table.scroll_to(y=origin.scroll, animate=False)
        if result and result.action.owner == "shell":
            if not result.action.requires_row or origin.target == table.target:
                self.action_invoke(result.action.id)
            return
        if origin.destination == "filter":
            table.filter_text = result.value if result else origin.filter_text
        self.refresh_inventory()
