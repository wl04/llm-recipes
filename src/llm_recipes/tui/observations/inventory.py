"""Scope checks and display fields for workspace snapshots."""

from dataclasses import dataclass, replace

from llm_recipes.application.contracts import Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import InventoryTable, Target
from llm_recipes.tui.workspaces.jobs.presentation import row_progress


@dataclass(frozen=True, slots=True)
class Selection:
    scope: Workspace
    snapshot: Snapshot | None
    target: Target | None
    filter_text: str

    @classmethod
    def capture(cls, table: InventoryTable) -> Selection:
        # The immutable snapshot includes the store, endpoint details and input revisions.
        return cls(table.scope, table.snapshot, table.target, table.filter_text)

    def read(self, observations: Observations) -> Snapshot:
        snapshot = observations.observe(self.scope)
        if snapshot.scope != self.scope:
            raise Problem(Reason.CHANGED, "Workspace changed")
        if len({row.key for row in snapshot.rows}) != len(snapshot.rows):
            raise Problem(Reason.CONFLICT, "Ambiguous inventory keys")
        if self.scope == Workspace.JOBS:
            return replace(snapshot, rows=tuple(job_row(row) for row in snapshot.rows))
        return snapshot

    def failure(self, error: Problem) -> Snapshot:
        return Snapshot(
            self.scope,
            "",
            "",
            0,
            problem=error.reason,
            blockers=(error.detail, error.remedy),
            fresh=False,
            offline=bool(self.snapshot and self.snapshot.offline),
        )


def job_row(row: Row) -> Row:
    summary = row_progress(row)
    if summary == row.summary:
        return row
    return replace(row, summary=summary, details=(("Target", row.summary), *row.details))
