"""Keep review and explicit job handoffs bound to the selected service or reservation."""

from collections.abc import Callable

from llm_recipes.application.contracts import Request, Row, Snapshot
from llm_recipes.domain.contracts import Options, Review
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.observations.inspection import Inspection
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.identity import identity, launch_summary
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail


def bound_review(
    reads: Reads,
    commands: JobCommands,
    snapshot: Snapshot,
    row: Row,
    operation: str,
    *,
    recheck: Callable[[], None],
    profile: Target | None = None,
) -> ReviewScreen:
    options: Options = (("revision", row.revision),)
    if launch := identity(row):
        lines = [
            launch_summary(snapshot, row),
            plain(f"Endpoint: {launch.endpoint} / Daemon: {launch.daemon}"),
            "Container:",
            launch.container,
        ]
        if operation == "instances.stop":
            lines.append("Managed endpoints stay reserved after stop.")
    else:
        clients = dict(row.details).get("clients", "unknown")
        lines = [plain(f"{row.label} / Clients: {clients}")]
    if profile:
        options += (("profile", profile.key), ("profile_revision", profile.revision))
        lines.append(plain(f"Replacement profile: {profile.key} / revision: {profile.revision}"))
    request = Request(operation, row.key, () if operation == "instances.verify" else options)
    binding = tuple(pair for pair in row.details if pair[0] in ("port", "service"))

    def preview() -> Review:
        recheck()
        return commands.operations.preview(request, snapshot)

    return ReviewScreen(
        reads,
        commands,
        Target(snapshot.store, row.key, row.revision),
        snapshot.offline,
        preview,
        operation=operation,
        subject="\n".join(lines),
        pinned=options + binding,
    )


def open_review[T](origin: Inspection[T], review: ReviewScreen) -> None:
    def restore(result: Result | None) -> None:
        if not origin.active:
            return
        receipt = result.receipt if result and result.action.id == "review.job" else None
        if receipt and receipt.store == review.scope[0]:
            target = Target(receipt.store, receipt.job_id, "")
            detail = JobDetail(
                origin.reads, review.commands, target, review.offline, receipt=receipt
            )
            origin.app.push_screen(detail, origin.restore)
        else:
            origin.reload()

    origin.reads.stop()
    origin.app.push_screen(review, restore)
