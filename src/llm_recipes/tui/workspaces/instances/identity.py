"""Bind instance observations to a single launch, never a name or port."""

import re
from dataclasses import dataclass

from llm_recipes.application.contracts import InstanceKey, Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain


def identity(row: Row) -> InstanceKey | None:
    facts = dict(row.details)
    endpoint, daemon, container = facts.get("endpoint"), facts.get("daemon"), facts.get("container")
    if (
        len(facts) != len(row.details)
        or not isinstance(endpoint, str)
        or not endpoint.strip()
        or not isinstance(daemon, str)
        or not daemon.strip()
        or not isinstance(container, str)
        or not re.fullmatch("[0-9a-f]{64}", container)
    ):
        return None
    key = InstanceKey(endpoint, daemon, container)
    return key if key.key == row.key else None


@dataclass(frozen=True, slots=True)
class Launch:
    store: str
    key: InstanceKey

    def inspect(
        self, observations: Observations, action: str | None = None
    ) -> tuple[Snapshot, Row]:
        snapshot = observations.observe(Workspace.INSTANCES)
        if snapshot.problem:
            raise Problem(
                snapshot.problem, " ".join(snapshot.blockers) or "Cannot inspect instance"
            )
        if (
            snapshot.scope != Workspace.INSTANCES
            or snapshot.store != self.store
            or not snapshot.fresh
        ):
            raise Problem(
                Reason.CHANGED, "Instance inspection changed or stale. Return and refresh."
            )
        matches = [row for row in snapshot.rows if row.key == self.key.key]
        if len(matches) != 1 or identity(matches[0]) != self.key:
            raise Problem(Reason.CHANGED, "Instance unavailable or replaced. Return and refresh.")
        row = matches[0]
        if action is not None and action not in row.actions:
            raise Problem(Reason.BLOCKED, row.summary or "Instance action unavailable")
        return snapshot, row


def busy(row: Row) -> bool:
    facts = dict(row.details)
    return bool(facts.get("busy") or facts.get("leases"))


def guidance(row: Row) -> str:
    if busy(row):
        return "Busy: check Jobs and endpoints before Verify, Benchmark or Stop."
    if "connect" not in row.actions:
        return f"{plain(row.state)}. Inspect Logs before connecting."
    return "Settings at launch. Editing the profile does not change this instance."


def launch_summary(snapshot: Snapshot, row: Row) -> str:
    facts = dict(row.details)
    started = facts.get("started_at")
    elapsed = ""
    if isinstance(started, (int, float)) and 0 < started <= snapshot.observed_at:
        elapsed = f" / {snapshot.observed_at - started:.0f}s"
    return plain(
        f"{row.state}{elapsed} / 127.0.0.1:{facts.get('port', '?')} / "
        f"Launch: {facts.get('profile', '?')} r{facts.get('profile_revision', '?')}"
    )
