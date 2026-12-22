"""Inspect managed bindings independently of running instances or saved profiles."""

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import InventoryTable, Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.review import bound_review, open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands


def checked(snapshot: Snapshot, scope: Workspace, store: str) -> Snapshot:
    if snapshot.problem:
        raise Problem(snapshot.problem, " ".join(snapshot.blockers) or "Inspection unavailable")
    if not snapshot.store or (store and snapshot.store != store) or snapshot.scope != scope:
        raise Problem(Reason.CHANGED, "Resource authority changed. Return and refresh.")
    if not snapshot.fresh:
        raise Problem(Reason.CHANGED, "Stale inspection. Refresh to check availability.")
    keys = {row.key for row in snapshot.rows if row.key and row.revision}
    if len(keys) != len(snapshot.rows):
        raise Problem(Reason.CONFLICT, "Ambiguous resource identity. Return and refresh.")
    return snapshot


def binding_actions(row: Row) -> tuple[str, ...]:
    facts = dict(row.details)
    port, service, leases = facts.get("port"), facts.get("service"), facts.get("leases")
    if (
        len(facts) != len(row.details)
        or type(port) is not int
        or not 0 < port <= 65535
        or not isinstance(service, str)
        or not service.strip()
        or not isinstance(facts.get("clients"), str)
        or type(leases) is not int
        or leases < 0
    ):
        raise Problem(Reason.INVALID, "Binding identity unavailable. Refresh to inspect.")
    if "reconcile" in row.actions:
        return ("reconcile",)
    return () if leases else row.actions


class Endpoints(Inspection[Snapshot]):
    BINDINGS = bindings("endpoints")
    DEFAULT_CSS = """
    Endpoints .reservations { height: 1fr; max-width: 94; }
    Endpoints .reservations > Static {
        height: 2; padding: 1 2 0 2; background: $panel; color: $secondary; text-style: bold;
    }
    Endpoints VerticalScroll {
        height: 1fr; min-height: 8; margin-top: 1; padding: 1 2; background: $panel;
    }
    """

    def __init__(
        self,
        reads: Reads,
        observations: Observations,
        commands: JobCommands,
        store: str,
        offline: bool,
    ) -> None:
        def read() -> Snapshot:
            snapshot = observations.observe(Workspace.INSTANCES, "endpoints")
            return checked(snapshot, Workspace.INSTANCES, self.store)

        super().__init__("endpoints", reads, offline, read, self.show_endpoints)
        self.store = store
        self.observations = observations
        self.commands = commands
        self.table = InventoryTable(Workspace.INSTANCES, subject="endpoints")
        self.rebinding: Row | None = None
        self.heading = ScreenHeading()
        self.panels = Vertical(classes="reservations")

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Instances")
        yield self.heading
        with self.panels:
            yield Static("Active and reserved ports")
            yield self.table
            with VerticalScroll():
                yield self.body
        yield self.bar

    def on_resize(self) -> None:
        self.heading.align_below_strip(self.app.size.width)
        self.panels.styles.margin = (1, frame_margin(self.app.size.width))
        super().on_resize()

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        if self.rebinding:
            self.choose_profile(self.rebinding)
            return
        self.table.loading = True
        self.heading.show_target("Managed endpoints", "Inspecting")
        self.present("Inspecting reserved ports…", "Inspecting…")
        super().reload(manual=manual)

    def receive(self, result: Snapshot | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.heading.show_target("Managed endpoints", "Unavailable")
        super().receive(result)

    def show_endpoints(self, snapshot: Snapshot) -> None:
        self.heading.show_target("Managed endpoints", f"Ports: {len(snapshot.rows)}")
        self.store = snapshot.store
        self.offline = snapshot.offline
        self.table.observe(snapshot)
        self.show_selection()

    def on_data_table_row_highlighted(self) -> None:
        if self.active and not self.table.loading and not self.rebinding:
            self.show_selection()

    def show_selection(self) -> None:
        snapshot = self.table.snapshot
        row = self.table.selected
        if not snapshot or not row:
            self.present(self.table.reason, "Reservations persist after stop")
            return
        try:
            actions = binding_actions(row)
        except Problem as error:
            self.receive(error)
            return
        facts = dict(row.details)
        lines = [
            plain(f"Port: {facts['port']} / Clients: {facts['clients']}"),
            "Reviewed service:",
            plain(facts["service"]),
        ]
        message = "Reservations survive Stop. Review changes before applying them."
        if not facts["clients"]:
            message = "No managed client. Stop does not retain this port."
        if row.state == "Pending":
            message = "Endpoint change pending. Check Jobs before reassignment."
        if facts["leases"]:
            message = "Active verification or benchmarking prevents stop or rebind."
        if "reconcile" in actions:
            message = "Inspect the interrupted client change before reassignment."
        if snapshot.blockers:
            message = plain(snapshot.blockers[0])
        lines.extend(plain(value) for value in (row.summary, *snapshot.blockers))
        self.present("\n".join(lines), message, actions=actions)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.context != "managed endpoint":
            super().dispatch(item)
            return
        row = self.table.selected
        action = item.id.removeprefix("endpoints.")
        if not row or self.table.loading or action not in row.actions:
            return
        if item.destination == "picker":
            self.choose_profile(row)
        else:
            self.review(row, action)

    def profiles(self) -> Snapshot:
        snapshot = self.observations.observe(Workspace.PROFILES)
        return checked(snapshot, Workspace.PROFILES, self.store)

    def choose_profile(self, row: Row) -> None:
        self.rebinding = row
        self.present("Inspecting replacement profiles…", "No changes submitted")

        def show(result: Snapshot | Problem) -> None:
            if not self.active:
                return
            if isinstance(result, Problem):
                if result.reason != Reason.INTERACTIVE:
                    self.rebinding = None
                self.receive(result)
                return
            self.rebinding = None
            if row != self.table.selected:
                self.reload()
                return

            def chosen(profile: Target | None) -> None:
                if profile and profile.store == self.store and row == self.table.selected:
                    self.review(row, "rebind", profile)
                else:
                    self.reload()

            self.app.push_screen(ResourcePicker(result), chosen)

        self.reads.start(self.profiles, show)

    def review(self, row: Row, action: str, profile: Target | None = None) -> None:
        snapshot = self.table.snapshot
        if not self.active or not snapshot or row != self.table.selected:
            return

        def recheck() -> None:
            current = self.query_result()
            if row not in current.rows or action not in binding_actions(row):
                raise Problem(Reason.CHANGED, "Binding changed. Return and refresh.")
            if profile and not any(
                candidate.key == profile.key and candidate.revision == profile.revision
                for candidate in self.profiles().rows
            ):
                raise Problem(Reason.CHANGED, "Replacement profile changed. Return and refresh.")

        review = bound_review(
            self.reads,
            self.commands,
            snapshot,
            row,
            f"endpoints.{action}",
            profile=profile,
            recheck=recheck,
        )
        open_review(self, review)
