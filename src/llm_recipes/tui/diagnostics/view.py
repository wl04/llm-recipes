"""Read-only Doctor evidence for one selected resource or store."""

from llm_recipes.application.contracts import Finding, Observations, StoragePaths
from llm_recipes.domain.contracts import Reason
from llm_recipes.tui.components.inventory import InventoryTable, plain
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads


def storage_path_lines(paths: StoragePaths) -> tuple[str, ...]:
    return (
        f"Registration: {paths.registration}",
        f"Registered data: {paths.registered_data or 'unavailable'}",
        f"Effective data ({paths.data_origin}): {paths.effective_data or 'unavailable'}",
        f"Registered database: {paths.registered_database or 'unavailable'}",
        f"Effective database: {paths.effective_database}",
    )


def evidence(finding: Finding) -> str:
    freshness = "fresh" if finding.fresh else "stale"
    reason = f" / {finding.reason}" if finding.reason else ""
    lines = [
        f"{finding.subject} / {finding.severity}{reason} / {freshness} @ {finding.observed_at:g}",
        finding.detail,
    ]
    paths = finding.storage_paths
    path_lines = storage_path_lines(paths) if paths is not None else ()
    mismatch = paths is not None and (
        paths.effective_data != paths.registered_data
        or paths.effective_database != paths.registered_database
    )
    if mismatch:
        lines.extend(path_lines)
    if finding.expected or finding.observed:
        lines.append(
            f"Expected: {finding.expected or 'unspecified'} / "
            f"Observed: {finding.observed or 'unavailable'}"
        )
    if finding.remedy:
        lines.append(f"Remedy: {finding.remedy}")
    if not mismatch:
        lines.extend(path_lines)
    return "\n".join(map(plain, lines))


class Diagnostics(Inspection[tuple[Finding, ...]]):
    BINDINGS = bindings("diagnostics")

    def __init__(self, reads: Reads, observations: Observations, table: InventoryTable) -> None:
        row = table.selected
        snapshot = table.snapshot
        scope = table.scope.value.removesuffix("s") if row else "store"
        target = row.key if row else ""
        subject = f"{scope} {target}" if target else scope
        store = f" / Store: {snapshot.store}" if snapshot and snapshot.store else ""
        self.scope_label = plain(f"Scope: {subject}{store}")
        super().__init__(
            "diagnostics",
            reads,
            bool(snapshot and snapshot.offline),
            lambda: observations.diagnose(scope, target),
            self.show_findings,
        )

    def show_findings(self, findings: tuple[Finding, ...]) -> None:
        lines = [self.scope_label]
        lines.extend(evidence(finding) for finding in findings)
        if not findings:
            lines.append("No findings reported for this scope.")
        self.present(
            "\n".join(lines),
            "Read only / r: Retry inspection",
            interactive=any(item.reason == Reason.INTERACTIVE for item in findings),
        )
