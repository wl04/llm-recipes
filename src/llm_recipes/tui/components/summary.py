"""Priority of inspection problems, blockers and current row facts."""

import time
from collections.abc import Sequence

from rich.text import Text

from llm_recipes.application.contracts import JobState, Row, Snapshot, Workspace
from llm_recipes.tui.components.inventory import InventoryTable, plain
from llm_recipes.tui.reviews.presentation import size
from llm_recipes.tui.workspaces.instances.identity import busy, guidance, identity, launch_summary
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, elapsed_clock

_PROFILE_HINTS = {
    "Check preparation": "Review preparation for this revision. No service will start.",
    "Prepared": "Prepared. Review the saved profile before starting.",
    "Prepared / recheck at Start": "Prepared. Review the saved profile. Start rechecks readiness.",
}


def profile_facts(row: Row, muted: str, *, roomy: bool) -> Text:
    """Keep ambiguous labels intact and leave the complete record in Details."""
    details = dict(row.details)
    model, separator, runtime = plain(row.summary).partition(" / ")
    lines: list[tuple[str, str]] = []
    if separator and " / " not in runtime:
        lines.extend((("Model", model), ("Runtime", runtime)))
    else:
        lines.append(("Resources", plain(row.summary)))
    if "verification" in details:
        lines.append(("Inference", plain(details["verification"])))
    if "service" in details:
        service = plain(details["service"])
        port = service.partition(" / ")[0].removeprefix("127.0.0.1:")
        if service.startswith("127.0.0.1:") and port.isdecimal():
            lines.append(("Port", f"{port} · loopback"))
        else:
            lines.append(("Service", service))
    return _labeled_facts(lines, muted, roomy=roomy)


def runtime_facts(row: Row, muted: str, *, roomy: bool) -> Text | None:
    """Show family counts without listing release IDs in the workspace."""
    details = dict(row.details)
    available = details.get("available")
    registered = details.get("releases")
    installations = details.get("installations")
    profiles = details.get("profiles")
    if not (
        isinstance(available, int)
        and isinstance(registered, int)
        and isinstance(installations, int)
        and isinstance(profiles, int)
    ):
        return None
    releases = []
    if available:
        releases.append(f"{available} packaged")
    if registered:
        releases.append(f"{registered} registered")
    profile_count = f"{profiles} profile" + ("s" if profiles != 1 else "")
    lines = (
        ("Releases", " · ".join(releases) or "None recorded"),
        ("Images", f"{installations} recorded" if installations else "None recorded"),
        ("Used by", profile_count if profiles else "No profiles"),
    )
    return _labeled_facts(lines, muted, roomy=roomy)


def model_facts(row: Row, muted: str, *, roomy: bool) -> Text:
    """Describe recorded model evidence without treating registration as file verification."""
    facts = dict(row.details)
    count = facts.get("variants")
    variant = "Unknown"
    if count == 1 and (name := facts.get("Variant 1")):
        variant = plain(name)
    elif isinstance(count, int) and count > 1:
        variant = f"{count} variants · choose in Variants"
    profiles = facts.get("profiles")
    consumers = "Unknown"
    if isinstance(profiles, int):
        consumers = f"{profiles} profile" + ("s" if profiles != 1 else "")
    return _labeled_facts(
        (("Variant", variant), ("Files", "Completeness unknown"), ("Used by", consumers)),
        muted,
        roomy=roomy,
    )


def _labeled_facts(lines: Sequence[tuple[str, str]], muted: str, *, roomy: bool) -> Text:
    result = Text()
    for label, value in lines:
        if result:
            result.append("\n\n" if roomy else "\n")
        result.append(f"{label:<15}", style=muted)
        result.append(value)
    return result


def workspace_state(table: InventoryTable, *, job_mode: str | None = None) -> str:
    if job_mode:
        return {
            "attention": "Needs attention",
            "history": "History",
            "lookup": "Receipt lookup",
        }[job_mode]
    snapshot = table.snapshot
    if table.loading:
        return "Refreshing"
    if snapshot is None or snapshot.problem:
        return "Refresh failed" if snapshot else "Unverified"
    if not snapshot.fresh:
        return "Unverified"
    if table.scope == Workspace.INSTANCES and not snapshot.rows and not snapshot.blockers:
        return "No instances"
    if table.missing and table.selected is None and not table.filter_text:
        return "Selection lost"
    if table.filter_text:
        return "Filtered" if table.visible_rows else "No matches"
    count = len(snapshot.rows)
    if table.scope == Workspace.MODELS:
        return "Local library" if count else "No models"
    if table.scope == Workspace.JOBS:
        return "Recent" if count else "No jobs"
    noun = {
        Workspace.PROFILES: ("profile", "profiles"),
        Workspace.RUNTIMES: ("family", "families"),
        Workspace.INSTANCES: ("instance", "instances"),
    }[table.scope][count != 1]
    return f"{count} {noun}" if count else f"No {noun}"


def _selected_facts(snapshot: Snapshot, row: Row, muted: str, *, roomy: bool) -> Text:
    scope = snapshot.scope
    if scope == Workspace.MODELS:
        return model_facts(row, muted, roomy=roomy)
    facts = dict(row.details)
    if scope == Workspace.PROFILES and "service" in facts:
        return profile_facts(row, muted, roomy=roomy)
    if (
        scope == Workspace.RUNTIMES
        and (content := runtime_facts(row, muted, roomy=roomy)) is not None
    ):
        return content
    if scope == Workspace.INSTANCES and identity(row):
        content = Text(plain(row.summary))
        for name, key in (
            ("API model ID", "served_id"),
            ("Inference", "inference"),
            ("Daemon", "daemon"),
        ):
            content.append(f"\n{name}: ", muted).append(plain(facts.get(key, "unknown")))
        content.append("\n\n" if roomy else "\n").append(launch_summary(snapshot, row))
        return content
    if scope == Workspace.JOBS and "steps" in facts:
        completed, steps = facts.get("completed"), facts.get("steps")
        progress = "Unknown"
        if isinstance(completed, int) and isinstance(steps, int) and 0 <= completed <= steps:
            progress = f"{completed} of {steps} steps"
        transferred, total = facts.get("transferred_bytes"), facts.get("transfer_total_bytes")
        if type(transferred) is int and type(total) is int and 0 <= transferred <= total:
            progress = f"{size(transferred)} / {size(total)}"
        elapsed = (
            elapsed_clock(
                JobState(row.state), facts.get("started_at"), facts.get("ended_at"), time.time()
            )
            if row.state in STATUS
            else ""
        )
        attempt = facts.get("attempt")
        if isinstance(attempt, int):
            progress = f"{progress} / attempt {attempt}"
        return _labeled_facts(
            (
                ("Store", plain(snapshot.store)),
                ("Target", plain(facts.get("Target", row.summary))),
                ("Progress", progress),
                ("Elapsed", elapsed or "Not recorded"),
            ),
            muted,
            roomy=False,
        )
    return Text(f"{plain(row.state)}\n{plain(row.summary)}")


def summary(
    table: InventoryTable, muted: str, *, roomy: bool, no_work: bool = False
) -> tuple[Text, str, str]:
    snapshot = table.snapshot
    row = table.selected
    tone = "normal"
    message = table.reason
    body = Text(message)
    if snapshot:
        for blocker in snapshot.blockers:
            if body:
                body.append("\n")
            body.append(plain(blocker))
        if snapshot.problem:
            tone = "failed"
        elif snapshot.blockers:
            message, tone = plain(snapshot.blockers[0]), "warning"
        elif not snapshot.fresh:
            message, tone = "Stale inspection. Refresh to check availability.", "warning"
        elif table.scope == Workspace.INSTANCES and not snapshot.rows and not table.loading:
            body = Text("A reserved port is not a running service.")
            message = "Start from a saved profile or manage reserved endpoints."
        elif row and not table.loading:
            body = _selected_facts(snapshot, row, muted, roomy=roomy)
        if row and not message and not snapshot.blockers:
            message = plain(row.state)
            if table.scope == Workspace.PROFILES:
                if no_work and message == "Check preparation":
                    message = "No preparation needed at last check. Review start separately."
                else:
                    message = _PROFILE_HINTS.get(message, message)
            elif table.scope == Workspace.JOBS:
                message = STATUS.get(row.state, message)
            elif table.scope == Workspace.RUNTIMES and "runtimes.build" in row.actions:
                message = "Choose an exact release to review a build. No model required."
            tone = {
                "ready": "success",
                "running": "active",
                "blocked": "warning",
                "failed": "failed",
            }.get(row.state, "normal")
            if table.scope == Workspace.INSTANCES and identity(row):
                message = guidance(row)
                if busy(row):
                    tone = "warning"
        if snapshot.offline:
            message = f"Offline / {message}"
    if table.filter_text:
        message += f" / Filter: {plain(table.filter_text)}"
    return body, message, tone
