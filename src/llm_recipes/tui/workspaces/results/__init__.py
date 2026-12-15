"""Browse verified benchmark receipts and explicitly export sensitive files."""

import asyncio
from pathlib import Path
from typing import override

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Static

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.workspaces.instances.endpoints import checked

from .monitor import Monitor
from .presentation import evidence

__all__ = ["Monitor", "Results"]


def _verified(service: Performance, target: Target) -> Resource:
    if not target.store or service.store != target.store:
        raise Problem(Reason.CHANGED, "Report store changed. Return and refresh.")
    report = service.reports.show(target.key)
    if (
        report.kind != Kind.REPORT
        or report.id != target.key
        or report.fingerprint != target.revision
    ):
        raise Problem(Reason.CHANGED, "Report changed. Return and refresh.")
    return report


def _destination(text: str) -> Path | None:
    path = Path(text)
    if not path.is_absolute() or not path.name or ".." in path.parts or not text.isprintable():
        return None
    return path


class Results(Inspection[Snapshot | str]):
    BINDINGS = bindings("results")

    def __init__(
        self, reads: Reads, service: Performance, offline: bool, *, target: Target | None = None
    ) -> None:
        super().__init__("results", reads, offline, self.inspect_report, self.show_report)
        self.service = service
        self.browse = target is None
        self.target = target
        self.summary = ""
        self.field = Input(placeholder="Absolute path to a new directory", id="report-directory")
        self.disclosure = Static("Ctrl+S exports sensitive native files. Use a private location.")
        self.field.display = self.disclosure.display = False
        self.exported: Path | None = None
        self.failure: Problem | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Benchmark results", classes="title")
            with VerticalScroll():
                yield self.body
            yield self.disclosure
            yield self.field
            yield self.bar

    def catalog(self) -> Snapshot:
        rows = tuple(
            Row(report.id, report.fingerprint, report.label, "Report", "Choose to verify")
            for report in self.service.reports.list()
        )
        snapshot = Snapshot(Workspace.JOBS, self.service.store, "", 0, rows)
        return checked(snapshot, Workspace.JOBS, self.service.store)

    def inspect_report(self) -> Snapshot | str:
        target = self.target
        return evidence(_verified(self.service, target)) if target else self.catalog()

    def inspecting(self) -> None:
        self.summary = ""
        self.present("Inspecting benchmark reports…", "Inspecting…")

    @override
    def reload(self, *, manual: bool = False) -> None:
        if self.active and not self.pending:
            self.inspecting()
            super().reload(manual=manual)

    def receive(self, result: Snapshot | str | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.summary = ""
            self.field.display = self.disclosure.display = False
            self.present(
                explain(result),
                "Report unavailable",
                "failed",
                interactive=result.reason == Reason.INTERACTIVE,
                actions=("select",) if self.browse else (),
            )
        else:
            super().receive(result)

    def show_report(self, result: Snapshot | str) -> None:
        if isinstance(result, Snapshot):
            if not result.rows:
                self.present("No benchmark reports.", "Refresh after a benchmark")
            else:
                self.present(
                    f"Benchmark reports: {len(result.rows)}\nF2: Choose report to inspect.",
                    "Choose a report",
                    actions=("select",),
                )
            return
        self.summary = result
        self.field.display = self.disclosure.display = True
        self.update_export()

    def update_export(self) -> None:
        actions = ("select",) if self.browse else ()
        path = _destination(self.field.value)
        if self.failure:
            self.present(
                f"{explain(self.failure)}\n{self.summary}",
                "Export failed / check the destination",
                "failed",
                actions=actions,
            )
        elif path and path == self.exported:
            self.present(self.summary, f"Exported to {plain(path)}", "success", actions=actions)
        elif path:
            self.present(self.summary, "Ctrl+S: Export report", actions=(*actions, "export"))
        else:
            self.present(self.summary, "Export requires a new absolute directory", actions=actions)

    def on_input_changed(self) -> None:
        if self.active and self.summary and not self.pending:
            self.failure = None
            self.update_export()

    def dispatch(self, item: Action) -> None:
        if not self.active or self.pending or not item.availability(self.context):
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if self.bar.layout_result.blocked:
            return
        if item.id == "results.select" and self.browse:
            self.inspecting()
            self.reads.start(self.catalog, self.pick)
        elif item.id == "results.export" and self.target and self.summary:
            path = _destination(self.field.value)
            if path and path != self.exported and not self.failure:
                self.pending = self.field.disabled = True
                self.present(self.summary, "Exporting…")
                self.app.run_worker(self.publish(self.target, path), group="reports")

    def pick(self, result: Snapshot | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.receive(result)
        else:
            self.app.push_screen(ResourcePicker(result, self.target), self.choose)

    def choose(self, target: Target | None) -> None:
        if target and self.target != target:
            self.target = target
            self.exported = self.failure = None
            self.field.value = ""
            self.query_one(VerticalScroll).scroll_home(animate=False)
        self.reload()

    def export(self, target: Target, path: Path) -> None:
        _verified(self.service, target)
        self.service.reports.export(target.key, path, expected=target.revision)

    async def publish(self, target: Target, path: Path) -> None:
        try:
            await asyncio.to_thread(self.export, target, path)
        except Problem as error:
            self.failure = error
        else:
            self.exported = path
        self.pending = self.field.disabled = False
        if self.failure:
            self.reload()
        elif self.active:
            self.update_export()
