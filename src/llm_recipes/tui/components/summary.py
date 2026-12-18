"""Priority of inspection problems, blockers and current row facts."""

from rich.text import Text

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.components.inventory import InventoryTable, plain
from llm_recipes.tui.workspaces.instances.identity import identity, launch_summary


def summary(table: InventoryTable) -> tuple[Text, str, str]:
    snapshot = table.snapshot
    row = table.selected
    body = [table.reason] if table.reason else []
    tone = "normal"
    message = table.reason
    if snapshot:
        body.extend(plain(blocker) for blocker in snapshot.blockers)
        if row:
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
    if row and not table.has_focus and not table.reason:
        content = Text.assemble(("Selected  ", "bold"), content)
    return content, message, tone
