"""Observe the host and the selected launch's device without starting work."""

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.endpoints import checked
from llm_recipes.tui.workspaces.instances.identity import identity


def _sample(service: Performance, snapshot: Snapshot, row: Row) -> Row:
    checked(snapshot, Workspace.INSTANCES, service.store)
    if not service.store or row not in snapshot.rows or not identity(row):
        raise Problem(Reason.CHANGED, "Instance identity unavailable. Return and refresh.")
    observed = service.observations.observe(Workspace.INSTANCES, "monitor:" + row.key)
    checked(observed, Workspace.INSTANCES, service.store)
    if len(observed.rows) != 1 or observed.rows[0].key != row.key:
        raise Problem(Reason.CHANGED, "Instance changed. Return and refresh.")
    return observed.rows[0]


def _measurements(sample: Row) -> str:
    facts = dict(sample.details)

    def value(key: str, unit: str = "") -> str:
        reading = facts.get(key)
        return "unavailable" if reading is None else f"{plain(reading)}{unit}"

    lines = [
        f"Host-wide resources / not per-process / {plain(sample.state)}",
        f"Device: {value('device')}",
        f"GPU busy: {value('gpu_busy_percent', '%')}",
        f"VRAM used: {value('vram_used_bytes', ' bytes')} / "
        f"total: {value('vram_total_bytes', ' bytes')}",
        f"Memory available: {value('memory_available_bytes', ' bytes')} / "
        f"total: {value('memory_total_bytes', ' bytes')}",
        f"CPU busy: {value('cpu_busy_ticks', ' ticks')} / "
        f"total: {value('cpu_total_ticks', ' ticks')}",
    ]
    if facts.get("unavailable"):
        lines.append(f"Unavailable: {value('unavailable')}")
    lines.append(f"Instance: {plain(sample.key)}")
    return "\n".join(lines)


class Monitor(Inspection[Row]):
    BINDINGS = bindings("monitor")

    def __init__(self, reads: Reads, service: Performance, snapshot: Snapshot, row: Row) -> None:
        super().__init__(
            "monitor",
            reads,
            snapshot.offline,
            lambda: _sample(service, snapshot, row),
            self.show_sample,
        )
        self.live = False

    @property
    def polling(self) -> bool:
        return self.live and self.active

    def receive(self, result: Row | Problem) -> None:
        self.live = False
        super().receive(result)

    def show_sample(self, sample: Row) -> None:
        self.live = True
        self.present(_measurements(sample), "Live host measurements / Esc: Back")
        self.reads.schedule(self.polling)
