"""Apply a confirmed removal under coordinated guards with recoverable journal evidence."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from docker_endpoint import DockerEngine
from local_artifacts import recipe_output_records, recipe_user_data, require_no_shared_source_scope
from removal_entries import EntryIdentity, RemovalEntry, pin_removal_entry
from removal_journal import (
    RemovalRecovery,
    create_deletion_journal,
    finish_deletion_retirement,
    open_deletion_journal,
    removal_journal_state,
)
from removal_mounts import require_safe_removal_mounts
from removal_safety import RemovalPlan, guard_removal_scope, plan_removal


@dataclass(frozen=True)
class RemovalResult:
    """What one confirmed removal execution applied."""

    operation: str
    deleted: tuple[Path, ...]


def execute_removal(
    plan: RemovalPlan,
    *,
    confirm: bool,
    confirm_user_data: bool = False,
    engine: DockerEngine | None = None,
    started: Callable[[str], None] | None = None,
) -> RemovalResult:
    """Delete exactly the confirmed recipe scope, not shared artifacts.

    Only ``confirm`` authorizes deletion, and ``confirm_user_data`` additionally authorizes
    deleting recipe-owned user data. A failure leaves published evidence that
    ``recover_removal`` consumes; nothing here infers scope from the filesystem alone.
    """
    if not confirm:
        raise ValueError(f"Removal of {plan.inventory.recipe} requires explicit confirmation")
    _require_user_data_approval(plan.inventory.user_data, confirm_user_data)
    operation = uuid.uuid4().hex
    prefix, models = plan.inventory.prefix, plan.inventory.models
    targets = _targets(plan)
    if not targets:
        raise ValueError(f"Nothing to remove for {plan.inventory.recipe}")
    with guard_removal_scope(plan, engine=engine):
        entries = tuple(
            pin_removal_entry(path, identity, operation=operation, index=index)
            for index, (path, identity) in enumerate(targets)
        )
        with (
            create_deletion_journal(
                prefix,
                operation,
                models,
                plan.inventory.recipe,
                entries,
                categories=plan.categories,
                user_data_approved=bool(plan.inventory.user_data) and confirm_user_data,
            ) as journal,
            _recoverable(operation),
        ):
            if started is not None:
                started(operation)
            journal.remove_entries(check=_mount_checker(prefix, models))
            journal.retire(verify=_final_check(plan))
    return RemovalResult(operation, tuple(path for path, _ in targets))


def recover_removal(
    prefix: Path,
    models: Path,
    operation: str,
    *,
    engine: DockerEngine | None = None,
) -> RemovalResult:
    """Finish one journaled removal from its saved deletion intent."""
    state = removal_journal_state(prefix, operation)
    if state == "retiring":
        finish_deletion_retirement(prefix, operation)
        return RemovalResult(operation, ())
    if state == "complete":
        return RemovalResult(operation, ())
    recovery = RemovalRecovery.read(prefix, operation)
    plan = plan_removal(
        prefix, models, recovery.recipe, categories=recovery.categories, recovery=recovery
    )
    if plan.inventory.models != recovery.models:
        raise ValueError(
            f"Removal operation {operation} was created for {recovery.models}, "
            f"not {plan.inventory.models}"
        )
    with (
        _recoverable(operation),
        guard_removal_scope(plan, engine=engine, recovery=recovery),
        open_deletion_journal(prefix, operation) as journal,
    ):
        if journal.progress != recovery.progress:
            raise ValueError("Removal journal changed since scope validation")
        saved = journal.entries
        _require_coverage(plan, saved, prefix)
        recipe_data = plan.inventory.models / "recipes" / recovery.recipe
        for entry in saved:
            if entry.path == recipe_data:
                _require_user_data_approval(
                    (*recipe_user_data(entry.path), *recipe_user_data(entry.quarantine)),
                    recovery.progress.user_data_approved,
                )
        journal.remove_entries(check=_mount_checker(prefix, models))
        journal.retire(verify=_final_check(plan))
    return RemovalResult(
        operation, tuple(entry.path for entry in saved if entry.state != "completed")
    )


@contextmanager
def _recoverable(operation: str) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as error:
        raise ValueError(f"Removal operation {operation} requires recovery: {error}") from error


def _require_user_data_approval(paths: tuple[Path, ...], confirm_user_data: bool) -> None:
    if not paths or confirm_user_data:
        return
    listed = ", ".join(str(path) for path in paths)
    raise ValueError(
        "Removal deletes recipe-owned user data; confirm user data explicitly: " + listed
    )


def _targets(plan: RemovalPlan) -> tuple[tuple[Path, tuple[int, int]], ...]:
    """Order approved paths so recorded children are removed with their parent."""
    selected: list[tuple[Path, tuple[int, int]]] = []
    records: dict[Path, tuple[int, int]] = {}
    for artifact in sorted(
        plan.inventory.artifacts, key=lambda item: (len(item.path.parts), str(item.path))
    ):
        record, pinned = artifact.ownership, artifact.ownership_identity
        if record is not None and pinned is not None:
            records[record] = (pinned[0], pinned[1])
        if any(path == artifact.path or artifact.path.is_relative_to(path) for path, _ in selected):
            continue
        selected.append((artifact.path, (artifact.device, artifact.inode)))
    return tuple(selected) + tuple(sorted(records.items()))


def _check_mounts(prefix: Path, models: Path, scopes: tuple[Path, ...]) -> None:
    require_safe_removal_mounts(prefix, models, scopes)


def _mount_checker(prefix: Path, models: Path) -> Callable[[RemovalEntry], None]:
    def check(entry: RemovalEntry) -> None:
        _check_mounts(prefix, models, (entry.path, entry.quarantine))
        require_no_shared_source_scope(prefix, models, entry.path, entry.quarantine)

    return check


def _require_coverage(plan: RemovalPlan, saved: tuple[RemovalEntry, ...], prefix: Path) -> None:
    """Require the journal to cover today's plan, with only own records and committed work extra.

    Pending entries must match the plan, an ownership record, or a pinned rename that made it to
    disk before the progress update. A durably detached or completed entry may no longer be planned.
    """
    planned = {path for path, _ in _targets(plan)}
    recorded = {entry.path for entry in saved}
    missing = sorted(str(path) for path in planned - recorded)
    if missing:
        raise ValueError(
            "Removal scope changed since the journal; review a new plan: " + ", ".join(missing)
        )
    models = plan.inventory.models
    for entry in saved:
        if any(
            entry.path.is_relative_to(item.path) or item.path.is_relative_to(entry.path)
            for item in plan.excluded
        ):
            raise ValueError(f"Deletion journal overlaps an unselected path: {entry.path}")
    allowed = planned | recipe_output_records(prefix, models, plan.inventory.recipe)
    extra = sorted(
        str(entry.path)
        for entry in saved
        if entry.state == "pending"
        and entry.path not in allowed
        and not _detached_before_record(entry)
    )
    if extra:
        raise ValueError("Deletion journal covers an unplanned path: " + ", ".join(extra))


def _detached_before_record(entry: RemovalEntry) -> bool:
    try:
        entry.path.lstat()
    except FileNotFoundError:
        try:
            return EntryIdentity.observe(entry.quarantine.lstat()) == entry.target
        except FileNotFoundError:
            return False
    return False


def _final_check(plan: RemovalPlan) -> Callable[[], None]:
    def verify() -> None:
        for path, _ in _targets(plan):
            _require_absent(path)
        remaining = plan_removal(
            plan.inventory.prefix,
            plan.inventory.models,
            plan.inventory.recipe,
            categories=plan.categories,
        )
        if remaining.inventory.artifacts or remaining.inventory.user_data or remaining.blockers:
            raise ValueError(
                "Removal left recipe-owned scope: "
                + "; ".join(
                    [
                        *(str(item.path) for item in remaining.inventory.artifacts),
                        *remaining.blockers,
                    ]
                )
            )

    return verify


def _require_absent(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise ValueError(f"Cannot verify removal of {path}: {error}") from error
    raise ValueError(f"Removal left a recipe-owned path: {path}")
