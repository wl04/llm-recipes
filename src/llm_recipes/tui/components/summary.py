"""Priority of inspection problems, blockers and current row facts."""

from collections.abc import Sequence

from rich.text import Text

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.tui.components.inventory import InventoryTable, plain
from llm_recipes.tui.workspaces.instances.identity import identity, launch_summary

_PROFILE_HINTS = {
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


def _labeled_facts(lines: Sequence[tuple[str, str]], muted: str, *, roomy: bool) -> Text:
    result = Text()
    for label, value in lines:
        if result:
            result.append("\n\n" if roomy else "\n")
        result.append(f"{label:<15}", style=muted)
        result.append(value)
    return result


def summary(table: InventoryTable) -> tuple[Text, str, str]:
    snapshot = table.snapshot
    row = table.selected
    body = [table.reason] if table.reason else []
    tone = "normal"
    message = table.reason
    if snapshot:
        body.extend(plain(blocker) for blocker in snapshot.blockers)
        if row and table.scope == Workspace.RUNTIMES:
            if not body:
                body.extend((plain(row.label), plain(row.state), plain(row.summary)))
        elif row:
            if table.scope == Workspace.INSTANCES and identity(row):
                body.append(launch_summary(snapshot, row))
                facts = dict(row.details)
                body.append(plain(row.summary))
                if facts.get("leases"):
                    body.append("Active verification or benchmarking prevents stop.")
                body.append(plain(f"Image: {facts.get('image', 'unknown')}"))
            else:
                body.extend((plain(row.label), plain(row.state), plain(row.summary)))
            body.extend(
                f"{plain(key)}: {plain(value)}" for key, value in row.details if key != "settings"
            )
        if snapshot.problem:
            tone = "failed"
        elif snapshot.blockers:
            message, tone = plain(snapshot.blockers[0]), "warning"
        elif not snapshot.fresh:
            message, tone = "Stale inspection. Refresh to check availability.", "warning"
        elif row and not message:
            message = plain(row.state)
            if table.scope == Workspace.PROFILES:
                message = _PROFILE_HINTS.get(message, message)
            tone = {
                "ready": "success",
                "running": "active",
                "blocked": "warning",
                "failed": "failed",
            }.get(row.state, "normal")
        if snapshot.offline:
            message = f"Offline / {message}"
    if table.filter_text:
        message += f" / Filter: {plain(table.filter_text)}"
    content = Text("\n".join(body))
    if row and not table.reason and snapshot and not snapshot.blockers:
        content.stylize("bold", 0, len(body[0]))
    if row and table.scope != Workspace.RUNTIMES and not table.has_focus and not table.reason:
        content = Text.assemble(("Selected  ", "bold"), content)
    return content, message, tone
