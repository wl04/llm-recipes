"""Inspect managed bindings independently of running instances or saved profiles."""

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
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

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Managed endpoints", classes="title")
            yield self.table
            with VerticalScroll():
                yield self.body
            yield self.bar

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        if self.rebinding:
            self.choose_profile(self.rebinding)
            return
        self.table.loading = True
        self.present("Inspecting reserved ports…", "Inspecting…")
        super().reload(manual=manual)

    def show_endpoints(self, snapshot: Snapshot) -> None:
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
        if facts["leases"]:
            lines.append("Active verification or benchmarking prevents stop or rebind.")
        if "reconcile" in actions:
            lines.append("Inspect the interrupted client change before reassignment.")
        lines.extend(plain(value) for value in (row.summary, *snapshot.blockers))
        self.present("\n".join(lines), plain(row.state), actions=actions)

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
