"""Textual launcher shell for immutable workspace observations."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.events import Resize
from textual.keys import key_to_character
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Input,
    OptionList,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
)
from textual.widgets.option_list import Option

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import (
    Instances,
    Job,
    Observations,
    Operations,
    Request,
    Snapshot,
    Workspace,
)
from llm_recipes.application.jobs.recovery import Recovery, RecoveryResult
from llm_recipes.application.profiles.workspace import ProfileWorkspace, Welcome
from llm_recipes.application.removal import Inventory
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.appearance import LauncherAppearance
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.components.frame import ScreenHeading, roomy_rows
from llm_recipes.tui.components.inventory import (
    InventoryTable,
    Target,
    details,
    plain,
    runtime_family_label,
)
from llm_recipes.tui.components.summary import profile_facts, runtime_facts, summary
from llm_recipes.tui.diagnostics.view import Diagnostics
from llm_recipes.tui.navigation.dialogs import (
    Dialog,
    More,
    QuitRequested,
    ResizeGuard,
    Result,
    RootScreen,
    confirmation_blocked,
    help_options,
    undersized,
)
from llm_recipes.tui.navigation.quit import QuitBlocker, QuitDialog, operation_label
from llm_recipes.tui.navigation.registry import (
    FIRST_USE_CHOICES,
    Action,
    Context,
    Placement,
    lookup,
    owned,
    validate,
)
from llm_recipes.tui.observations.inspection import Inspection
from llm_recipes.tui.observations.inventory import Selection
from llm_recipes.tui.observations.reads import Reads, active_inventory, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.settings.editor import SettingsEditor
from llm_recipes.tui.workspaces.instances.workspace import InstanceWorkspace
from llm_recipes.tui.workspaces.jobs.browser import JobBrowser, Mode, Page, Query
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.profiles.editor import Editor
from llm_recipes.tui.workspaces.profiles.launch import ProfileDetails, guard_preparation
from llm_recipes.tui.workspaces.profiles.presentation import introductory
from llm_recipes.tui.workspaces.resources import Resources
from llm_recipes.tui.workspaces.runtimes.picker import ReleasePicker, build_picker

WIDTHS = [(0, "-compact"), (120, "-wide")]
HEIGHTS = [(0, "-short"), (26, "-tall")]


@dataclass(frozen=True, slots=True)
class Origin:
    source: Workspace
    target: Target | None
    scroll: float
    focus: Widget | None


class LauncherApp(LauncherAppearance, inherit_bindings=False):
    """Browse local inventories, review work and inspect explicitly selected jobs."""

    ENABLE_COMMAND_PALETTE = False
    CSS = files("llm_recipes").joinpath("tui/styles/shell.tcss").read_text(encoding="utf-8")
    HORIZONTAL_BREAKPOINTS: list[tuple[int, str]] | None = WIDTHS
    VERTICAL_BREAKPOINTS: list[tuple[int, str]] | None = HEIGHTS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key, f"invoke_key('{key}')", show=False)
        for key in dict.fromkeys(
            key for owner in ("shell", "filter") for item in owned(owner) for key in item.keys
        )
        if key != "enter"
    ]

    def __init__(
        self,
        observations: Observations,
        *,
        operations: Operations | None = None,
        recovery: Recovery | None = None,
        instances: Instances | None = None,
        profiles: ProfileWorkspace | None = None,
        runtimes: RuntimeWorkspace | None = None,
        performance: Performance | None = None,
        cleanup: Inventory | None = None,
        authenticate: Callable[[], None] | None = None,
        run_here: Callable[[Job], Job] | None = None,
        check_access: Callable[[Job], Job] | None = None,
    ) -> None:
        validate()
        super().__init__()
        self.observations = observations
        self.locate: Target | None = None
        self.welcome: Welcome | None = None
        self.empty_profiles_snapshot: Snapshot | None = None
        self.reads = Reads(self, authenticate)
        self.commands = (
            JobCommands(
                operations,
                launches=(observations, instances) if instances else None,
                performance=performance,
                run_here=run_here,
                check_access=check_access,
                recovery=recovery,
            )
            if operations
            else None
        )
        self.runtimes = runtimes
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
        self.filters = {
            scope: Input(placeholder=f"Filter {scope.title()}", classes="workspace-filter")
            for scope in Workspace
        }
        self.filter_origin: Widget | None = None
        self.heading = ScreenHeading()
        self.tables[Workspace.PROFILES].show_header = False
        self.runtime_heading = ScreenHeading()
        self.tables[Workspace.RUNTIMES].show_header = False
        choices: list[Option | None] = []
        for identifier, (label, hint) in FIRST_USE_CHOICES.items():
            if choices:
                choices.append(None)
            choices.append(Option(Text(f"  {label:<25}{hint}"), id=identifier))
        self.first_use = OptionList(*choices, id="first-use")
        self.first_use.display = False
        self.profile_inventory = Vertical(classes="inventory")
        self.profile_title = Static("Saved profiles", id="profile-title")
        self.selection_title = Static(id="selection-title")
        self.runtime_title = Static("Runtime families", id="runtime-title")
        self.runtime_selection_title = Static(id="runtime-selection-title")
        self.job_browser = JobBrowser(recovery) if recovery and self.commands else None
        self.recent_job_focus: Widget | None = None
        self.summaries = {scope: Static() for scope in Workspace}
        self.summary_panes = {scope: VerticalScroll(classes="summary") for scope in Workspace}
        self.summary_selections: dict[Workspace, tuple[InventoryTable, str, str | None]] = {}
        self.bar = ActionBar("shell", "filter")
        self.bar.add_class("-frame")
        self.first_read = True

    def get_default_screen(self) -> RootScreen:
        return RootScreen()

    def compose(self) -> ComposeResult:
        with self.tabs:
            for scope in Workspace:
                with TabPane(f" {lookup(f'shell.{scope}').label} ", id=scope):
                    if scope == Workspace.PROFILES:
                        yield self.heading
                    elif scope == Workspace.RUNTIMES:
                        yield self.runtime_heading
                    inventory = (
                        self.profile_inventory
                        if scope == Workspace.PROFILES
                        else Vertical(classes="inventory")
                    )
                    with inventory:
                        self.filters[scope].display = False
                        yield self.filters[scope]
                        if scope == Workspace.PROFILES:
                            yield self.profile_title
                            yield self.first_use
                        elif scope == Workspace.RUNTIMES:
                            yield self.runtime_title
                        yield self.tables[scope]
                        if scope == Workspace.JOBS and self.job_browser:
                            yield self.job_browser.field
                            yield self.job_browser.table
                    with self.summary_panes[scope]:
                        if scope == Workspace.PROFILES:
                            yield self.selection_title
                        elif scope == Workspace.RUNTIMES:
                            yield self.runtime_selection_title
                        yield self.summaries[scope]
        yield self.bar

    def on_mount(self) -> None:
        self.reads.timer = self.set_interval(2, self.poll, pause=True)

    def quit_blocker(self) -> QuitBlocker | None:
        for screen in self.screen_stack:
            if isinstance(screen, Editor) and screen.pending:
                return QuitBlocker(
                    screen.profile_label,
                    "Go Back and review the profile save result before quitting.",
                )
        commands = self.commands
        if not commands:
            return None
        if job := commands.session_job:
            return QuitBlocker(
                f"{operation_label(job.review.operation, job.review.target)} · Job {plain(job.id)}",
                "Keep the launcher open until the worker exits. Go Back and check Jobs.",
            )
        for attempt in commands.unanswered.values():
            if attempt.sending:
                return QuitBlocker(
                    operation_label(attempt.review.operation, attempt.review.target),
                    "A job submission is in progress. Go Back and wait for the result.",
                )
        return None

    def unsaved_edits(self) -> tuple[str, ...]:
        edits = []
        table = self.table
        field = self.filters[table.scope]
        if field.display and field.value != table.filter_text:
            edits.append("The filter edit will be lost.")
        for screen in self.screen_stack:
            if isinstance(screen, Dialog) and (warning := screen.exit_warning):
                edits.append(warning)
            elif isinstance(screen, SettingsEditor) and screen.has_changes:
                edits.append("Unsaved settings will be lost.")
        return tuple(edits)

    def on_quit_requested(self, event: QuitRequested) -> None:
        if event.origin is not self.screen:
            return
        if isinstance(event.origin, ResizeGuard) and isinstance(self.screen_stack[-2], QuitDialog):
            event.origin.dismiss()
            self.screen_stack[-1].call_after_refresh(self.resume_quit)
            return
        self.request_quit()

    def resume_quit(self) -> None:
        if isinstance(self.screen, QuitDialog):
            self.screen.review()

    def request_quit(self) -> None:
        self.reads.stop()
        snapshot = self.table.snapshot
        origin = self.screen
        prompt = QuitDialog(
            compact=isinstance(origin, ResizeGuard),
            reads=self.reads,
            edits=self.unsaved_edits,
            workspace=self.table.scope if origin is self.screen_stack[0] else None,
            store=snapshot.store if snapshot else "",
            jobs=lambda: self.observations.observe(Workspace.JOBS),
            blocker=self.quit_blocker,
        )

        def back(_: Result | None) -> None:
            if self.screen is origin and not undersized(self.size):
                if isinstance(origin, Inspection):
                    origin.reload()
                else:
                    self.refresh_inventory()

        self.push_screen(prompt, back)

    def on_unmount(self) -> None:
        self.reads.close()

    def poll(self) -> None:
        if self.reads.worker or undersized(self.size):
            return
        if isinstance(self.screen, Inspection) and self.screen.polling:
            self.screen.reload()
        elif self.context.owner == "shell":
            if browser := self.browsing_jobs:
                if browser.polling and not browser.pending:
                    self.refresh_job_browser(browser, background=True)
            elif active_inventory(self.table.snapshot):
                self.refresh_inventory(background=True)

    @property
    def table(self) -> InventoryTable:
        if browser := self.browsing_jobs:
            return browser.table
        return self.tables[Workspace(self.tabs.active or "profiles")]

    @property
    def browsing_jobs(self) -> JobBrowser | None:
        browser = self.job_browser
        return browser if browser and browser.mode and self.tabs.active == "jobs" else None

    @property
    def context(self) -> Context:
        if len(self.screen_stack) != 1 or undersized(self.size):
            return Context("covered")
        if self.filters[self.table.scope].display:
            return Context("filter")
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
        starting = table.scope == Workspace.PROFILES and self.first_use.display
        instances = self.instances if table.scope == Workspace.INSTANCES else None
        browser = self.browsing_jobs
        modes: tuple[str, ...] = ()
        if browser:
            modes = browser.actions()
        elif (
            self.job_browser
            and table.scope == Workspace.JOBS
            and snapshot
            and snapshot.store
            and snapshot.fresh
            and not snapshot.problem
        ):
            modes = ("job_attention", "job_history", "job_lookup")
        return Context(
            "shell",
            "" if browser and browser.destination else table.reason,
            job_rows=(
                browser.destination is not None
                if browser
                else table.scope == Workspace.JOBS and self.commands is not None
            ),
            recovery_view=browser is not None,
            inline_actions=tuple(FIRST_USE_CHOICES) if starting else (),
            empty_profiles=self.show_empty_profiles(table),
            instance_rows=instances is not None,
            actions=(
                instances.actions(table)
                if instances
                else self.resources.actions(table, starting=starting)
                if self.resources
                else ()
            )
            + modes,
            prepare=table.scope == Workspace.PROFILES and "prepare" in actions,
            build=(
                self.runtimes is not None
                and table.scope == Workspace.RUNTIMES
                and "runtimes.build" in actions
            ),
            interactive=(
                not table.loading
                and self.reads.authenticate is not None
                and snapshot is not None
                and snapshot.problem == Reason.INTERACTIVE
            ),
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "invoke_key":
            key = str(parameters[0])
            if isinstance(self.focused, Input) and key_to_character(key) is not None:
                return False
            item = self.bound_action(key)
            return self.check_action("invoke", (item.id,)) if item else False
        if action == "invoke":
            item = lookup(str(parameters[0]))
            if item.destination == "more" and not self.bar.layout_result.overflow:
                return False
            return item.availability(self.context)
        return super().check_action(action, parameters)

    def bound_action(self, key: str) -> Action | None:
        context = self.context
        return next(
            (
                item
                for item in owned(context.owner)
                if key in item.keys and item.availability(context) is not False
            ),
            None,
        )

    def action_invoke_key(self, key: str) -> None:
        if self.check_action("invoke_key", (key,)) and (item := self.bound_action(key)):
            self.action_invoke(item.id)

    def on_resize(self, event: Resize) -> None:
        self.tabs.set_class(event.size.width >= 160, "-extra-wide")
        self.tabs.set_class(event.size.height >= 45, "-extra-tall")
        self.call_later(self.check_size)

    def check_size(self) -> None:
        if undersized(self.size):
            if isinstance(self.screen, QuitDialog) and self.screen.compact:
                if confirmation_blocked(self.size):
                    self.reads.stop()
                    self.screen.dismiss()
            elif not any(isinstance(screen, ResizeGuard) for screen in self.screen_stack):
                for button in self.screen.query(ActionButton):
                    button.pointer_press.cancel()
                self.reads.stop()
                self.push_screen(ResizeGuard())
            return
        for scope in (Workspace.PROFILES, Workspace.RUNTIMES):
            self.tables[scope].set_roomy(roomy_rows(self.size))
        if self.welcome and self.first_use.display:
            facts = introductory(self.welcome, wide=self.size.width >= 120)
            self.summaries[Workspace.PROFILES].update(Text(facts))
        elif self.context.owner == "shell" and self.table.scope == Workspace.PROFILES:
            body, _, _ = self.present_profiles(self.table, *summary(self.table))
            self.summaries[Workspace.PROFILES].update(body)
        elif self.context.owner == "shell" and self.table.scope == Workspace.RUNTIMES:
            body, _, _ = self.present_runtimes(self.table, *summary(self.table))
            self.summaries[Workspace.RUNTIMES].update(body)
        if isinstance(self.screen, QuitDialog) and self.screen.compact:
            self.reads.stop()
            self.screen.dismiss()
        if isinstance(self.screen, ResizeGuard):
            self.screen.dismiss()
            if isinstance(self.screen, QuitDialog):
                self.resume_quit()
            if isinstance(self.screen, (Inspection, ReleasePicker)):
                self.screen.reload()
            elif self.context.owner == "shell" or self.screen.id == "details":
                self.refresh_inventory()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == self.tabs.active and self.context.owner == "shell":
            self.refresh_inventory()

    def show_empty_profiles(self, table: InventoryTable) -> bool:
        return (
            table.scope == Workspace.PROFILES
            and not table.loading
            and not table.filter_text
            and not self.filters[table.scope].display
            and self.empty_profiles_snapshot is not None
            and table.snapshot is self.empty_profiles_snapshot
        )

    def focus_inventory(self) -> None:
        table = self.table
        if table.scope == Workspace.PROFILES and self.first_use.display:
            self.set_focus(self.first_use)
        elif self.show_empty_profiles(table):
            self.set_focus(self.bar.query_one("#shell-new", ActionButton))
        else:
            self.set_focus(table)

    def refresh_inventory(self, *, manual: bool = False, background: bool = False) -> None:
        if browser := self.browsing_jobs:
            self.refresh_job_browser(browser, manual=manual)
            return
        table = self.table
        screen = self.screen
        selection = Selection.capture(table)
        focus = self.focused
        refresh_focus: Widget = table
        if not background:
            # Disabling a focused action otherwise transfers Enter to its neighbour.
            move_from_empty = (
                isinstance(focus, ActionButton)
                and focus.item.id == "shell.new"
                and self.show_empty_profiles(table)
            )
            if isinstance(focus, ActionButton) and (
                focus.item.requires_row or focus.item.context == "interactive-required"
            ):
                self.set_focus(table)
            table.loading = True
            self.present()
            if move_from_empty:
                refresh_focus = self.tabs.query_one(Tabs)
                self.set_focus(refresh_focus)

        def read() -> tuple[Snapshot, Welcome | None, bool]:
            snapshot = selection.read(self.observations)
            if (
                not self.resources
                or snapshot.scope != Workspace.PROFILES
                or not snapshot.fresh
                or snapshot.rows
                or snapshot.problem
                or selection.filter_text
            ):
                return snapshot, None, False
            if not self.resources.matches_store(snapshot.store):
                raise Problem(Reason.CHANGED, "Store changed")
            profiles = self.resources.profiles
            welcome = profiles.welcome()
            if welcome:
                if welcome.store != snapshot.store:
                    raise Problem(Reason.CHANGED, "Store changed")
                return snapshot, welcome, False
            catalog = profiles.profiles.catalog
            has_inputs = bool(catalog.list(Kind.VARIANT) or catalog.list(Kind.RELEASE))
            if has_inputs and catalog.list(Kind.PROFILE):
                return selection.read(self.observations), None, False
            return snapshot, None, has_inputs

        def apply(result: tuple[Snapshot, Welcome | None, bool] | Problem) -> None:
            if screen is not self.screen or table is not self.table or undersized(self.size):
                return
            if selection != Selection.capture(table):
                self.refresh_inventory(background=background)
                return
            focus_before_apply = self.focused
            snapshot, self.welcome, has_inputs = (
                (selection.failure(result), None, False) if isinstance(result, Problem) else result
            )
            self.empty_profiles_snapshot = snapshot if has_inputs else None
            table.observe(snapshot)
            if table.scope == Workspace.PROFILES:
                show_choices = self.welcome is not None and not table.filter_text
                self.first_use.display = show_choices
                self.tabs.set_class(show_choices, "-welcome")
                self.profile_title.update(
                    "What would you like to do?" if show_choices else "Saved profiles"
                )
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
                if (
                    self.first_read
                    or self.focused is None
                    or (focus_before_apply is table and not table.display)
                    or (focus is self.first_use and not self.first_use.display)
                ):
                    self.focus_inventory()
                elif (
                    isinstance(focus, ActionButton)
                    and self.focused is refresh_focus
                    and not background
                ):
                    if focus.display and not focus.disabled:
                        self.set_focus(focus)
                    elif refresh_focus is not table:
                        self.focus_inventory()
                self.first_read = False

        self.reads.start(read, apply, manual=manual)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.table:
            self.present()

    def on_descendant_focus(self) -> None:
        if self.context.owner == "shell" and self.table.selected:
            self.present()

    def present_profiles(
        self, table: InventoryTable, body: Text, message: str, tone: str
    ) -> tuple[Text, str, str]:
        empty = self.show_empty_profiles(table)
        self.profile_inventory.display = not empty
        table.display = not (self.first_use.display or empty)
        self.heading.badge.display = not empty
        self.profile_title.display = not self.filters[table.scope].display
        snapshot = table.snapshot
        row = table.selected
        self.selection_title.display = bool(row)
        pane = self.summary_panes[table.scope]
        if pane.has_class("-multi-gpu") and not self.first_use.display:
            pane.remove_class("-multi-gpu")
            pane.styles.max_height = None
        if self.welcome and self.first_use.display:
            self.heading.show_target("Get started", "Empty library")
            if not table.loading:
                if self.welcome.blockers:
                    message, tone = plain(self.welcome.blockers[0]), "warning"
                else:
                    message = "Storage verified. Use the arrow keys, then Enter to choose."
                if snapshot and snapshot.offline:
                    message = f"Offline / {message}"
            self.selection_title.display = True
            count = len(self.welcome.devices)
            self.selection_title.update(
                f"This device · {count} GPUs" if count > 1 else "This device"
            )
            pane.set_class(count > 1, "-multi-gpu")
            pane.styles.max_height = count + 2 + len(self.welcome.blockers) if count > 1 else None
            facts = introductory(self.welcome, wide=self.size.width >= 120)
            return Text(facts), message, tone

        if empty:
            self.heading.show_target("Library", "")
            self.selection_title.display = True
            self.selection_title.update("No saved profiles")
            if snapshot and not snapshot.blockers:
                message = "Offline" if snapshot.offline else ""
            return Text("Create a profile from a model or start with a runtime."), message, tone

        count = len(snapshot.rows) if snapshot else 0
        state = f"{count} profile" + ("s" if count != 1 else "")
        if table.loading:
            state = "Refreshing"
        elif not snapshot or snapshot.problem or not snapshot.fresh:
            state = "Unverified"
        elif table.filter_text:
            state = "Filtered"
        self.heading.show_target("Library", state)
        if row:
            marker = "" if table.has_focus else "Selected  "
            self.selection_title.update(Text(marker + plain(row.label), overflow="fold"))
            if (
                snapshot
                and not snapshot.blockers
                and not table.reason
                and "service" in dict(row.details)
            ):
                body = profile_facts(
                    row,
                    self.get_theme_variable_defaults()["launcher-muted"],
                    roomy=roomy_rows(self.size),
                )
        return body, message, tone

    def present_runtimes(
        self, table: InventoryTable, body: Text, message: str, tone: str
    ) -> tuple[Text, str, str]:
        self.runtime_title.display = not self.filters[table.scope].display
        self.runtime_selection_title.display = False
        snapshot = table.snapshot
        row = table.selected
        if table.loading:
            state = "Refreshing"
        elif not snapshot or snapshot.problem or not snapshot.fresh:
            state = "Unverified"
        elif table.filter_text:
            state = "Filtered"
        else:
            count = len(snapshot.rows)
            state = f"{count} family" if count == 1 else f"{count} families"
        self.runtime_heading.show_target("Runtimes", state)
        if not row or not snapshot or table.reason or snapshot.blockers:
            return body, message, tone

        muted = self.get_theme_variable_defaults()["launcher-muted"]
        if (facts := runtime_facts(row, muted, roomy=roomy_rows(self.size))) is None:
            return body, message, tone
        self.runtime_selection_title.display = True
        self.runtime_selection_title.update(Text(runtime_family_label(row.label), overflow="fold"))
        if message == row.state and "runtimes.build" in row.actions:
            message = "Choose an exact release to review a build. No model required."
        return facts, message, tone

    def present(self) -> None:
        if not self.screen_stack:
            return
        table = self.table
        body, message, tone = summary(table)
        if browser := self.browsing_jobs:
            body, message, tone = browser.summary()
            if browser.origin and browser.origin.offline:
                message = f"Offline / {message}"
        if table.scope == Workspace.PROFILES:
            body, message, tone = self.present_profiles(table, body, message, tone)
        elif table.scope == Workspace.RUNTIMES:
            body, message, tone = self.present_runtimes(table, body, message, tone)
        if self.filters[table.scope].display:
            self.bar.present(Context("filter"), "Clear the field to see all rows. Esc: Back")
            return
        self.summaries[table.scope].update(body)
        row = table.selected
        store = table.snapshot.store if table.snapshot else ""
        selection = (table, store, row.key if row else None)
        if self.summary_selections.get(table.scope) != selection:
            self.summary_selections[table.scope] = selection
            self.summary_panes[table.scope].scroll_home(animate=False, immediate=True)
        self.bar.present(self.inventory_context(), message, tone)
        if isinstance(self.screen, Dialog) and self.screen.view == "details":
            self.screen.body.update(Text(table.reason or (details(row) if row else "")))
        self.refresh_bindings()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list is not self.first_use:
            return
        event.stop()
        if event.option_id:
            self.choose_starter(event.option_id)

    def choose_starter(self, identifier: str) -> None:
        if (
            self.context.owner == "shell"
            and identifier in self.context.inline_actions
            and self.welcome
            and not self.table.loading
            and not self.first_use.disabled
        ):
            self.action_invoke(identifier)

    def on_inventory_table_activated(self, event: InventoryTable.Activated) -> None:
        if (
            event.table is self.table
            and self.focused is self.table
            and event.target == self.table.target
        ):
            if (browser := self.browsing_jobs) and browser.destination is None:
                if browser.selected_attempt:
                    self.action_invoke("shell.job_check")
                return
            for item in owned("shell"):
                if item.binding == "enter" and item.availability(self.context):
                    self.action_invoke(item.id)
                    return

    def edit_filter(self) -> None:
        self.reads.stop()
        table = self.table
        field = self.filters[table.scope]
        self.filter_origin = self.focused
        field.value = table.filter_text
        field.display = True
        self.set_focus(field)
        self.tabs.query_one(Tabs).disabled = True
        table.disabled = True
        self.first_use.disabled = True
        self.present()

    def finish_filter(self, *, apply: bool) -> None:
        table = self.table
        field = self.filters[table.scope]
        if apply:
            table.filter_text = field.value
        if table.scope == Workspace.PROFILES and self.empty_profiles_snapshot is not None:
            table.loading = True
        field.display = False
        self.tabs.query_one(Tabs).disabled = False
        table.disabled = False
        self.first_use.disabled = False
        origin, self.filter_origin = self.filter_origin, None
        self.present()
        if not apply and origin and origin.display and not origin.disabled:
            self.set_focus(origin)
        else:
            self.focus_inventory()
        self.refresh_inventory()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self.filters[self.table.scope]:
            event.stop()
            self.action_invoke("filter.apply")
            return
        if (browser := self.browsing_jobs) and event.input is browser.field:
            if self.context.owner == "shell" and "job_query" in browser.actions():
                self.submit_job_query(browser)
            event.stop()

    def on_input_changed(self, event: Input.Changed) -> None:
        if (browser := self.browsing_jobs) and event.input is browser.field and browser.dirty:
            self.reads.stop()
            browser.pending = False
            browser.checked = None
            self.present()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, ActionButton):
            self.action_invoke(event.button.item.id)

    def action_invoke(self, identifier: str) -> None:
        if self.check_action("invoke", (identifier,)) is not True:
            return
        item = lookup(identifier)
        if item.destination == "help":
            self.open_dialog(item)
        elif item.id == "shell.details" and self.context.inline_actions:
            if (option := self.first_use.highlighted_option) and option.id:
                self.choose_starter(option.id)
        elif item.owner == "filter":
            self.finish_filter(apply=item.command == "apply")
        elif item.destination == "quit":
            self.request_quit()
        elif item.destination == "filter":
            self.edit_filter()
        elif item.placement == Placement.TAB:
            if self.tabs.active == item.destination:
                self.focus_inventory()
                self.refresh_inventory()
            else:
                self.set_focus(None)
                self.tabs.active = item.destination
        elif item.command.startswith("job_"):
            self.job_browser_action(item.command)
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

    def open_jobs_mode(self, mode: Mode | None) -> None:
        browser = self.job_browser
        recent = self.tables[Workspace.JOBS]
        if not browser or self.tabs.active != "jobs" or self.context.owner != "shell":
            return
        origin = browser.origin or recent.snapshot
        if mode and (not origin or not origin.store or origin.problem):
            return
        self.reads.stop()
        if not browser.mode:
            self.recent_job_focus = self.focused
        browser.pending = False
        browser.show(mode, origin if mode else None)
        recent.display = mode is None
        if mode:
            self.set_focus(browser.field if browser.field.display else browser.table)
        else:
            focus = self.recent_job_focus
            self.set_focus(focus if focus and focus.is_mounted and not focus.disabled else recent)
        self.refresh_inventory()

    def job_browser_action(self, action: str) -> None:
        if action == "job_recent":
            self.open_jobs_mode(None)
        elif action == "job_attention":
            self.open_jobs_mode("attention")
        elif action == "job_history":
            self.open_jobs_mode("history")
        elif action == "job_lookup":
            self.open_jobs_mode("lookup")
        elif browser := self.browsing_jobs:
            if action == "job_query":
                self.submit_job_query(browser)
            elif action == "job_check":
                self.check_job_receipt(browser)
            elif action in ("job_next", "job_previous"):
                browser.change_page(forward=action == "job_next")
                self.refresh_job_browser(browser)
            elif action in ("job_acknowledge", "job_abandon"):
                self.dismiss_job_attempt(browser, abandon=action == "job_abandon")

    def submit_job_query(self, browser: JobBrowser) -> None:
        if browser.pending:
            return
        self.reads.stop()
        browser.reset_page()
        browser.text = browser.field.value.strip()
        if browser.mode == "history":
            self.set_focus(browser.table)
        self.refresh_job_browser(browser)

    def current_job_query(self, browser: JobBrowser, query: Query) -> bool:
        return (
            self.browsing_jobs is browser
            and browser.query == query
            and self.context.owner == "shell"
        )

    def refresh_job_browser(
        self, browser: JobBrowser, *, manual: bool = False, background: bool = False
    ) -> None:
        query = browser.query
        if not query:
            return
        if query.mode == "lookup":
            if query.text and not browser.dirty:
                self.check_job_receipt(browser)
            else:
                self.present()
            return
        if browser.dirty:
            self.present()
            return
        if not background:
            browser.pending = True
            self.present()

        def apply(result: Page | Problem) -> None:
            if self.current_job_query(browser, query):
                browser.present_page(result)
                self.present()
                self.reads.schedule(browser.polling)

        self.reads.start(lambda: browser.read(query), apply, manual=manual)

    def check_job_receipt(self, browser: JobBrowser, *, open_at: Origin | None = None) -> None:
        query, key, attempt = browser.query, browser.selected_key, browser.selected_attempt
        if not query or not key or (not attempt and query.mode != "lookup"):
            return
        previous = browser.result
        expected = previous.receipt if open_at and previous else None
        browser.checked = None
        browser.error = ""
        browser.pending = True
        self.present()

        def read() -> RecoveryResult:
            if attempt:
                return browser.recovery.check(attempt)
            return browser.recovery.lookup(query.store, key)

        def apply(result: RecoveryResult | Problem) -> None:
            if not self.current_job_query(browser, query):
                return
            browser.pending = False
            if not browser.dirty and (browser.selected_key, browser.selected_attempt) == (
                key,
                attempt,
            ):
                if isinstance(result, Problem):
                    browser.error = explain(result)
                else:
                    browser.checked = (key, attempt, result)
                    if (
                        open_at
                        and expected
                        and self.commands
                        and browser.origin
                        and result.job
                        and result.receipt
                        and (result.receipt.job_id, result.receipt.digest)
                        == (expected.job_id, expected.digest)
                    ):
                        detail = JobDetail(
                            self.reads,
                            self.commands,
                            Target(expected.store, expected.job_id, ""),
                            browser.origin.offline,
                            receipt=result.receipt,
                        )
                        self.push_screen(
                            detail, lambda outcome, origin=open_at: self.restore(origin, outcome)
                        )
                        return
            self.present()
            self.reads.schedule(browser.polling)

        self.reads.start(read, apply)

    def dismiss_job_attempt(self, browser: JobBrowser, *, abandon: bool) -> None:
        attempt, query = browser.selected_attempt, browser.query
        if not attempt or not query or browser.pending:
            return
        result = browser.result
        browser.checked = None
        command = browser.recovery.abandon_absent if abandon else browser.recovery.acknowledge
        browser.pending = True
        self.present()

        async def dismiss() -> None:
            try:
                await asyncio.to_thread(command, attempt)
            except Problem as error:
                self.notify(explain(error), severity="warning")
            else:
                if self.commands:
                    for intent, item in tuple(self.commands.unanswered.items()):
                        if item.durable == attempt:
                            del self.commands.unanswered[intent]
                    receipt = result.receipt if result else None
                    if receipt and receipt.history_cleared:
                        self.commands.cleared[receipt.store, receipt.digest] = receipt
            if self.current_job_query(browser, query):
                self.refresh_job_browser(browser)

        self.run_worker(dismiss(), group="admissions")

    def open_dialog(self, item: Action) -> None:
        table = self.table
        origin = Origin(
            table.scope,
            table.target,
            table.scroll_y,
            self.focused,
        )
        self.reads.stop()
        if item.id == "shell.packaged" or item.id == "shell.build":
            snapshot, commands, runtimes = table.snapshot, self.commands, self.runtimes
            if snapshot and commands and runtimes:
                family = table.selected.key if item.id == "shell.build" and table.selected else None
                picker = build_picker(self.reads, commands, runtimes, snapshot, family=family)
                self.push_screen(picker, lambda _: self.restore(origin, None))
            return
        dialog: Dialog | ReleasePicker | None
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
        elif item.destination == "job" and self.commands and (browser := self.browsing_jobs):
            if (destination := browser.destination) is None or not browser.origin:
                return
            job_target, digest, receipt = destination
            if receipt:
                self.check_job_receipt(browser, open_at=origin)
                return
            dialog = JobDetail(
                self.reads,
                self.commands,
                job_target,
                browser.origin.offline,
                expected_digest=digest,
            )
        elif item.scopes and self.resources and table.scope != Workspace.INSTANCES:
            dialog = self.resources.dialog(item, table, starting=self.first_use.display)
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
            dialog = More(self.bar.layout_result.overflow, self.context)
        elif item.destination == "help":
            hint = (
                "On the tab strip, press Left or Right to switch workspaces."
                if self.context.owner == "shell"
                else ""
            )
            dialog = Dialog("help", text=hint, choices=help_options(self.context))
        else:
            text = details(table.selected) if item.requires_row and table.selected else ""
            dialog = Dialog(item.destination, text=text)
        if isinstance(dialog, ReleasePicker):
            self.push_screen(dialog, lambda _: self.restore(origin, None))
        else:
            self.push_screen(dialog, lambda result: self.restore(origin, result))

    def restore(self, origin: Origin, result: Result | None) -> None:
        table = self.table
        if table.scope != origin.source or self.context.owner not in ("shell", "filter"):
            return
        locate_actions = {"editor.save", "duplicate.confirm", "rename.confirm"}
        if result and result.action.id in locate_actions and table.snapshot:
            self.locate = Target(table.snapshot.store, result.value, "")
            table.filter_text = ""
        focus = origin.focus
        if focus and focus.is_mounted and focus.display and not focus.disabled:
            self.set_focus(focus, scroll_visible=False)
        elif self.context.owner == "filter":
            self.set_focus(self.filters[table.scope], scroll_visible=False)
        else:
            self.focus_inventory()
        if self.context.owner == "filter":
            return
        table.scroll_to(y=origin.scroll, animate=False)
        if result and result.action.owner == "shell":
            if not result.action.requires_row or origin.target == table.target:
                self.action_invoke(result.action.id)
            return
        self.refresh_inventory()
