"""Textual launcher shell for immutable workspace observations."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from importlib.resources import files
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.events import Click, Resize
from textual.keys import key_to_character
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Input,
    OptionList,
    Tab,
    TabbedContent,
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
    Receipt,
    Request,
    Snapshot,
    Workspace,
)
from llm_recipes.application.jobs.recovery import Recovery, RecoveryResult
from llm_recipes.application.profiles.workspace import ProfileWorkspace, Welcome
from llm_recipes.application.removal import Inventory
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.appearance import LauncherAppearance
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.components.frame import WorkspaceFrame, roomy_rows
from llm_recipes.tui.components.inventory import (
    InventoryTable,
    Target,
    details,
    plain,
    runtime_family_label,
)
from llm_recipes.tui.components.summary import summary, workspace_state
from llm_recipes.tui.diagnostics.view import Diagnostics
from llm_recipes.tui.navigation.controls import ControlsOrigin, ControlsOverlay
from llm_recipes.tui.navigation.dialogs import (
    Dialog,
    QuitRequested,
    ResizeGuard,
    Result,
    RootScreen,
    confirmation_blocked,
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
from llm_recipes.tui.workspaces.profiles.launch import ProfileDetails, guard_preparation, start
from llm_recipes.tui.workspaces.profiles.presentation import introductory
from llm_recipes.tui.workspaces.profiles.workflow import ProfileFlow
from llm_recipes.tui.workspaces.resources import Resources
from llm_recipes.tui.workspaces.runtimes.build import BuildState, RuntimeBuild
from llm_recipes.tui.workspaces.runtimes.picker import ReleasePicker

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
        *(
            Binding(key, f"invoke_key('{key}')", show=False)
            for key in dict.fromkeys(
                key for owner in ("shell", "filter") for item in owned(owner) for key in item.keys
            )
            if key != "enter"
        ),
        Binding("left", "switch_workspace(-1)", show=False),
        Binding("right", "switch_workspace(1)", show=False),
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
        admit_session_build: Callable[[Review, str], Receipt | Review] | None = None,
        check_access: Callable[[Job], Job] | None = None,
    ) -> None:
        validate()
        super().__init__()
        self.observations = observations
        self.locate: Target | None = None
        self.no_work_target: Target | None = None
        self.welcome: Welcome | None = None
        self.first_use_snapshot: Snapshot | None = None
        self.first_use_library: tuple[str, bool] | None = None
        self.reads = Reads(self, authenticate)
        self.commands = (
            JobCommands(
                operations,
                observations=observations,
                profiles=profiles,
                launches=(observations, instances) if instances else None,
                performance=performance,
                run_here=run_here,
                admit_session_build=admit_session_build,
                check_access=check_access,
                recovery=recovery,
            )
            if operations
            else None
        )
        self.runtimes = runtimes
        self.build_state = BuildState()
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
        self.profile_flow = ProfileFlow(self, self.resources) if self.resources else None
        self.tabs = TabbedContent(initial="profiles")
        self.tables = {scope: InventoryTable(scope) for scope in Workspace}
        self.filters = {
            scope: Input(placeholder=f"Filter {scope.title()}", classes="workspace-filter")
            for scope in Workspace
        }
        self.filter_origin: Widget | None = None
        choices: list[Option | None] = []
        for identifier, (label, hint) in FIRST_USE_CHOICES.items():
            if choices:
                choices.append(None)
            choices.append(Option(Text(f"  {label:<25}{hint}"), id=identifier))
        self.first_use = OptionList(*choices, id="first-use")
        self.first_use.display = False
        browser = self.job_browser = JobBrowser(recovery) if recovery and self.commands else None
        self.recent_job_focus: Widget | None = None
        self.frames = {
            scope: WorkspaceFrame(
                scope,
                self.tables[scope],
                self.filters[scope],
                before_table=(self.first_use,) if scope == Workspace.PROFILES else (),
                after_table=(browser.field, browser.table)
                if scope == Workspace.JOBS and browser
                else (),
            )
            for scope in Workspace
        }
        self.summary_selections: dict[Workspace, tuple[InventoryTable, str, str | None]] = {}
        self.bar = ActionBar("shell", "filter")
        self.bar.add_class("-frame")
        self.first_read = True

    def get_default_screen(self) -> RootScreen:
        return RootScreen()

    def compose(self) -> ComposeResult:
        with self.tabs:
            for scope in Workspace:
                yield self.frames[scope]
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
            elif active_inventory(self.table.snapshot) or (
                self.profile_flow and self.profile_flow.current() and self.profile_flow.polling
            ):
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
        starting = self.show_first_use(table)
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
        starter = self.first_use.highlighted_option if starting else None
        base = Context(
            "shell",
            "" if browser and browser.destination else table.reason,
            job_rows=(
                browser.destination is not None
                if browser
                else table.scope == Workspace.JOBS and self.commands is not None
            ),
            recovery_view=browser is not None,
            inline_actions=tuple(FIRST_USE_CHOICES) if starting else (),
            workspace=table.scope,
            starter=starter.id if starter and starter.id else "",
            empty_models=table.empty_models,
            empty_instances=instances is not None and not table.display,
            instance_rows=instances is not None,
            actions=(
                instances.actions(table)
                if instances
                else self.resources.actions(table, starting=starting)
                if self.resources
                else ()
            )
            + tuple(action for action in modes if self.resources or action != "job_inspect_models"),
            prepare=table.scope == Workspace.PROFILES and "prepare" in actions,
            interactive=(
                not table.loading
                and self.reads.authenticate is not None
                and snapshot is not None
                and snapshot.problem == Reason.INTERACTIVE
            ),
        )
        return self.profile_flow.context(base, table) if self.profile_flow else base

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
        if self.profile_flow and self.profile_flow.attempt:
            self.profile_flow.painted = None
            self.call_after_refresh(self.profile_flow.measure, self.profile_flow.attempt)

    def on_inventory_table_reflowed(self) -> None:
        if self.profile_flow and self.profile_flow.current():
            self.present()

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
        if self.welcome and self.show_first_use(self.table):
            frame = self.frames[Workspace.PROFILES]
            frame.body.update(self.present_device_panel(frame, self.welcome))
        elif self.context.owner == "shell" and not self.table.loading:
            frame = self.frames[self.table.scope]
            body, _, _ = self.present_frame(self.table)
            frame.body.update(body)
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

    def action_switch_workspace(self, direction: int) -> None:
        if self.context.owner != "shell":
            return
        focus = self.focused
        if not (
            focus is self.table
            or focus is self.first_use
            or (focus is None and self.table.loading)
            or (focus and focus.id == "shell-endpoints" and not self.table.display)
        ):
            return
        tabs = self.tabs.query_one(Tabs)
        if direction > 0:
            tabs.action_next_tab()
        else:
            tabs.action_previous_tab()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == self.tabs.active and self.context.owner == "shell":
            # Loading tables cannot take focus. The read focuses the landing control
            # only if the operator hasn't moved to another control in the meantime.
            self.set_focus(None)
            self.refresh_inventory()
            if self.browsing_jobs:
                self.focus_inventory()

    def on_click(self, event: Click) -> None:
        # Clicking the active tab does not send TabActivated.
        if (
            isinstance(event.widget, Tab)
            and self.context.owner == "shell"
            and event.widget is self.tabs.get_tab(self.table.scope)
        ):
            if self.table.loading:
                self.set_focus(None)
            else:
                self.focus_inventory()

    def show_first_use(self, table: InventoryTable) -> bool:
        return (
            table.scope == Workspace.PROFILES
            and not table.loading
            and not table.filter_text
            and not self.filters[table.scope].display
            and self.first_use_snapshot is not None
            and table.snapshot is self.first_use_snapshot
        )

    def focus_empty_instances(self, table: InventoryTable) -> None:
        if (
            self.context.owner == "shell"
            and self.table is table
            and not table.display
            and self.focused is None
        ):
            self.focus_inventory()

    def focus_inventory(self) -> None:
        table = self.table
        if self.show_first_use(table):
            self.set_focus(self.first_use)
        elif (browser := self.browsing_jobs) and (browser.dirty or browser.mode == "lookup"):
            self.set_focus(browser.field)
        elif table.scope == Workspace.INSTANCES and not table.display:
            # A background refresh can finish while the action bar is unmounting.
            button = self.bar.query_one_optional("#shell-endpoints", ActionButton)
            if button is not None and button.display and not button.disabled:
                self.set_focus(button)
        else:
            self.set_focus(table)

    def refresh_inventory(self, *, manual: bool = False, background: bool = False) -> None:
        if manual:
            self.no_work_target = None
        if browser := self.browsing_jobs:
            self.refresh_job_browser(browser, manual=manual)
            return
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
            if focus is self.first_use:
                self.set_focus(table)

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
            has_inputs = False
            if welcome is None:
                catalog = profiles.profiles.catalog
                if not (catalog.list(Kind.VARIANT) or catalog.list(Kind.RELEASE)):
                    return snapshot, None, False
                has_inputs = True
                welcome = profiles.device_info()
                if catalog.list(Kind.PROFILE):
                    return selection.read(self.observations), None, False
            if welcome.store != snapshot.store:
                raise Problem(Reason.CHANGED, "Store changed")
            return snapshot, welcome, has_inputs

        def apply(result: tuple[Snapshot, Welcome | None, bool] | Problem) -> None:
            if screen is not self.screen or table is not self.table or undersized(self.size):
                return
            if selection != Selection.capture(table):
                self.refresh_inventory(background=background)
                return
            focus_before_apply = self.focused
            snapshot, welcome, has_inputs = (
                (selection.failure(result), None, False) if isinstance(result, Problem) else result
            )
            if table.scope == Workspace.PROFILES:
                self.welcome = welcome
                self.first_use_snapshot = snapshot if welcome else None
                if welcome and self.first_use_library != (snapshot.store, has_inputs):
                    choice = "shell.new"
                    self.first_use.highlighted = self.first_use.get_option_index(choice)
                    self.first_use_library = (snapshot.store, has_inputs)
                elif snapshot.fresh and snapshot.rows:
                    self.first_use_library = None
            table.observe(snapshot)
            if (
                snapshot.scope == Workspace.RUNTIMES
                and self.runtimes
                and self.commands
                and self.context.owner == "shell"
                and snapshot.fresh
                and not snapshot.problem
            ):
                build = RuntimeBuild(
                    self.reads, self.commands, self.runtimes, snapshot, self.build_state
                )
                self.push_screen(build, self.leave_runtimes)
                return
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
                    or (focus_before_apply is self.first_use and not self.first_use.display)
                ):
                    self.focus_inventory()
                elif (
                    isinstance(focus, ActionButton)
                    and self.focused is table
                    and not background
                    and focus.display
                    and not focus.disabled
                ):
                    self.set_focus(focus)
                if table.scope == Workspace.INSTANCES and not table.display:
                    self.call_after_refresh(self.focus_empty_instances, table)
                self.first_read = False

        self.reads.start(read, apply, manual=manual)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.table:
            self.present()

    def on_descendant_focus(self) -> None:
        if self.context.owner == "shell" and self.table.selected:
            self.present()

    def present_device_panel(self, frame: WorkspaceFrame, welcome: Welcome) -> Text:
        count = len(welcome.devices)
        wide = self.size.width >= 120
        roomy = roomy_rows(self.size)
        facts = introductory(welcome, wide=wide, roomy=roomy)
        # The tab, heading, choices and gap, pane padding, and action bar occupy 20 rows.
        available_rows = self.size.height - 20 - int(self.size.height >= 45)
        if count > 1 and roomy and len(facts.splitlines()) + 4 > available_rows:
            roomy = False
            facts = introductory(welcome, wide=wide, roomy=False)
        padded = roomy or (count > 1 and wide and len(facts.splitlines()) + 3 <= available_rows)
        frame.show_selection(f"This device · {count} GPUs" if count > 1 else "This device")
        pane = frame.summary
        pane.set_class(count > 1, "-multi-gpu")
        pane.set_class(roomy, "-roomy-device")
        pane.set_class(padded, "-padded-device")
        frame_rows = 1 + int(roomy) + 2 * int(padded)  # Caption, caption gap, and vertical padding.
        pane.styles.max_height = len(facts.splitlines()) + frame_rows
        return Text(facts)

    def present_profile_entry(
        self, table: InventoryTable, frame: WorkspaceFrame, body: Text, message: str, tone: str
    ) -> tuple[Text, str, str]:
        starting = self.show_first_use(table)
        self.first_use.display = starting
        self.tabs.set_class(starting, "-welcome")
        frame.inventory_title.update("What would you like to do?" if starting else "Saved profiles")
        table.display = not starting
        snapshot = table.snapshot
        pane = frame.summary
        if not starting or not self.welcome:
            pane.remove_class("-multi-gpu", "-padded-device", "-roomy-device")
            pane.styles.max_height = None
            return body, message, tone

        has_inputs = self.first_use_library == (self.welcome.store, True)
        badge = "No saved profiles" if has_inputs else "Empty library"
        frame.heading.show_target("Get started", badge)
        if snapshot and not snapshot.blockers:
            if self.welcome.blockers:
                message, tone = plain(self.welcome.blockers[0]), "warning"
            else:
                prefix = "" if has_inputs else "Storage verified. "
                message = f"{prefix}Use the arrow keys, then Enter to choose."
            if snapshot.offline:
                message = f"Offline / {message}"
        return self.present_device_panel(frame, self.welcome), message, tone

    def present_frame(self, table: InventoryTable) -> tuple[Text, str, str]:
        scope = table.scope
        frame = self.frames[scope]
        browser = self.browsing_jobs
        frame.inventory_title.display = not (
            frame.field.display or (browser and browser.field.display)
        )
        title = "Library" if scope == Workspace.PROFILES else lookup(f"shell.{scope}").label
        frame.heading.show_target(
            title, workspace_state(table, job_mode=browser.mode if browser else None)
        )
        row = table.selected
        label = row.label if row else ""
        unverified = bool(table.snapshot and (table.snapshot.problem or not table.snapshot.fresh))
        if not row and unverified and (target := table.missing):
            label = next(
                (
                    entry.label
                    for entry in table.visible_rows
                    if entry and entry.key == target.key and entry.revision == target.revision
                ),
                "",
            )
        if scope == Workspace.RUNTIMES:
            label = runtime_family_label(label) if label else ""
        if unverified and label:
            label = f"Last known · {label}"
        if scope == Workspace.JOBS and row and "steps" in dict(row.details):
            label = f"{label} · {row.key}"
        if scope == Workspace.INSTANCES:
            snapshot = table.snapshot
            empty = bool(
                snapshot
                and snapshot.fresh
                and not snapshot.problem
                and not snapshot.blockers
                and not snapshot.rows
                and not frame.field.display
                and not table.loading
                and self.instances
                and self.commands
            )
            frame.set_class(empty, "-empty")
            frame.inventory.display = table.display = not empty
            if empty:
                label = "No running instances"
        frame.show_selection(
            label if not browser else "",
            selected=table.display
            and scope != Workspace.RUNTIMES
            and not table.has_focus
            and not unverified,
        )
        if browser:
            body, message, tone = browser.summary()
            if browser.origin and browser.origin.offline:
                message = f"Offline / {message}"
            return body, message, tone
        muted = self.get_theme_variable_defaults()["launcher-muted"]
        working = bool(
            self.profile_flow and scope == Workspace.PROFILES and row and not table.loading
        )
        frame.set_class(working, "-working")
        if self.profile_flow and scope == Workspace.PROFILES:
            self.profile_flow.select(table)
            if working and row and self.profile_flow.snapshot is table.snapshot:
                self.present_profile_entry(table, frame, Text(), "", "normal")
                return self.profile_flow.render(frame, row, muted)
        body, message, tone = summary(
            table,
            muted,
            roomy=roomy_rows(self.size),
            no_work=self.no_work_target is not None and table.target == self.no_work_target,
        )
        if scope == Workspace.PROFILES:
            return self.present_profile_entry(table, frame, body, message, tone)
        return body, message, tone

    def present(self) -> None:
        if not self.screen_stack:
            return
        table = self.table
        if not table.loading and table.target != self.no_work_target:
            self.no_work_target = None
        frame = self.frames[table.scope]
        body, message, tone = self.present_frame(table)
        if self.filters[table.scope].display:
            self.bar.present(Context("filter"), "Clear the field to see all rows. Esc: Back")
            return
        row = table.selected
        store = table.snapshot.store if table.snapshot else ""
        selection = (table, store, row.key if row else None)
        refreshing_selection = (
            table.loading
            and row is not None
            and self.browsing_jobs is None
            and self.summary_selections.get(table.scope) == selection
        )
        # Keep the scroll extent without painting unverified facts during the read.
        frame.body.visible = not refreshing_selection
        if not refreshing_selection:
            frame.body.update(body)
        if self.summary_selections.get(table.scope) != selection:
            self.summary_selections[table.scope] = selection
            frame.summary.scroll_home(animate=False, immediate=True)
        self.bar.present(self.inventory_context(), message, tone)
        if self.profile_flow and self.profile_flow.attempt and self.profile_flow.current():
            self.call_after_refresh(self.profile_flow.measure, self.profile_flow.attempt)
        if isinstance(self.screen, Dialog) and self.screen.view == "details":
            self.screen.body.update(Text(table.reason or (details(row) if row else "")))
        self.refresh_bindings()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list is self.first_use and self.context.inline_actions:
            self.present()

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
            and self.show_first_use(self.table)
            and not self.first_use.disabled
        ):
            self.action_invoke(identifier)

    def on_inventory_table_activated(self, event: InventoryTable.Activated) -> None:
        if (
            event.table is self.table
            and self.focused is self.table
            and event.target == self.table.target
        ):
            context = self.context
            if event.target is None and not context.empty_models:
                return
            if identifier := context.inventory_enter:
                self.action_invoke(identifier)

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
        if table.scope == Workspace.PROFILES and self.first_use_snapshot is not None:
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
        elif self.profile_flow and (
            identifier.startswith("shell.profile_")
            or identifier in ("shell.start", "shell.prepare", "shell.preparation")
        ):
            self.profile_flow.dispatch(item)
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

    def inspect_job_receipt_models(self, browser: JobBrowser, origin: Origin) -> None:
        receipt, query = browser.cleared_import, browser.query
        if not receipt or not query or not browser.origin or not self.resources:
            return

        def back(error: Problem | None) -> None:
            table = browser.table
            result = browser.result
            if (
                not self.current_job_query(browser, query)
                or table.target != origin.target
                or result is None
                or result.receipt != receipt
            ):
                return
            if error:
                browser.error = explain(error)
            self.present()
            self.restore_focus(origin, table)
            table.scroll_to(y=origin.scroll, animate=False)
            self.reads.schedule(browser.polling)

        self.resources.open_receipt_models(receipt, browser.origin.offline, back)

    def leave_runtimes(self, result: Result | None) -> None:
        self.set_focus(None)
        self.tabs.active = result.action.destination if result else Workspace.PROFILES

    def open_dialog(self, item: Action) -> None:
        table = self.table
        origin = Origin(table.scope, table.target, table.scroll_y, self.focused)
        if item.destination == "receipt_models" and (browser := self.browsing_jobs):
            self.inspect_job_receipt_models(browser, origin)
            return
        self.reads.stop()
        if item.id == "shell.packaged":
            self.tabs.active = Workspace.RUNTIMES
            return
        dialog: Dialog | None
        if item.destination == "diagnostics":
            dialog = Diagnostics(self.reads, self.observations, table.snapshot, table.selected)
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
            dialog = self.resources.dialog(
                item,
                table,
                starting=self.show_first_use(table),
                focus_blocker=self.context.profile_action == "shell.edit",
            )
            if not dialog:
                self.refresh_inventory()
                return
        elif (
            self.instances
            and (item.context in ("instance", "instance inventory") or item.scopes)
            and table.scope == Workspace.INSTANCES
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
            review_screen = ReviewScreen(
                self.reads,
                commands,
                target,
                snapshot.offline,
                lambda: commands.operations.preview(request, snapshot),
                subject=(
                    plain(f"{table.selected.label} · {table.selected.summary}")
                    if table.selected
                    else ""
                ),
                guard=lambda review: guard_preparation(target, review),
                review_start=(
                    partial(
                        start,
                        self.reads,
                        commands,
                        snapshot,
                        table.selected,
                        self.resources.profiles,
                    )
                    if self.resources and table.selected
                    else None
                ),
            )

            def return_to_profile(result: Result | None) -> None:
                self.no_work_target = target if review_screen.no_preparation_needed else None
                self.restore(origin, result)

            self.push_screen(review_screen, return_to_profile)
            return
        elif item.destination in ("more", "help"):
            row = table.selected
            scope = table.scope
            controls_origin = ControlsOrigin(
                row.label if row else origin.target.key if origin.target else scope.title(),
                row.state if row else table.reason,
                f"{scope.title()} tasks",
            )
            dialog = ControlsOverlay(
                "more" if item.destination == "more" else "help",
                controls_origin,
                self.context,
                overflow=self.bar.layout_result.overflow,
                typing=isinstance(origin.focus, Input),
            )
        else:
            text = details(table.selected) if item.requires_row and table.selected else ""
            dialog = Dialog(item.destination, text=text)
        self.push_screen(dialog, lambda result: self.restore(origin, result))

    def restore(self, origin: Origin, result: Result | None) -> None:
        table = self.table
        if table.scope != origin.source or self.context.owner not in ("shell", "filter"):
            return
        locate_actions = {"editor.save", "duplicate.confirm", "rename.confirm"}
        if result and result.action.id in locate_actions and table.snapshot:
            self.locate = Target(table.snapshot.store, result.value, "")
            table.filter_text = ""
        self.restore_focus(origin, table)
        if self.context.owner == "filter":
            return
        table.scroll_to(y=origin.scroll, animate=False)
        if result and result.action.owner == "shell":
            if not result.action.requires_row or origin.target == table.target:
                self.action_invoke(result.action.id)
            return
        self.refresh_inventory()

    def restore_focus(self, origin: Origin, table: InventoryTable) -> None:
        focus = origin.focus
        if focus and focus.is_mounted and focus.display and not focus.disabled:
            self.set_focus(focus, scroll_visible=False)
        elif self.context.owner == "filter":
            self.set_focus(self.filters[table.scope], scroll_visible=False)
        else:
            self.focus_inventory()
