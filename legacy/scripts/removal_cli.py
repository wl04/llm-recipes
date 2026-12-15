"""Preview, confirm, execute, and recover recipe removal and selective cleaning."""

import argparse
import json
import sys
from pathlib import Path

from paths import runtime_prefix
from recipe_ids import canonical_recipe_id
from removal_execution import RemovalResult, execute_removal, recover_removal
from removal_journal import removal_journal_state
from removal_safety import RemovalPlan, plan_removal
from terminal_output import status_line


def removal_command(args: argparse.Namespace) -> int:
    """Preview a removal plan, or apply it when ``--yes`` confirms the exact previewed scope."""
    plan = plan_removal(
        runtime_prefix().expanduser().resolve(),
        args.models.expanduser().resolve(),
        canonical_recipe_id(args.recipe),
        categories=tuple(args.artifacts) if getattr(args, "artifacts", None) else None,
    )
    if args.yes_user_data and args.dry_run:
        raise ValueError("--yes-user-data authorizes deletion, so it requires --yes")
    if args.dry_run:
        _report(args, plan, state="preview")
        return int(bool(plan.blockers))
    if plan.blockers:
        raise ValueError(f"{_title(plan)} is blocked: {'; '.join(plan.blockers)}")
    if plan.inventory.user_data and not args.yes_user_data:
        raise ValueError(
            f"{_title(plan)} covers {len(plan.inventory.user_data)} recipe-owned user-data "
            "path(s); pass --yes-user-data to authorize deleting them"
        )
    if not args.json:
        _preview(plan)
    operation: str | None = None

    def started(identifier: str) -> None:
        nonlocal operation
        operation = identifier

    try:
        result = execute_removal(
            plan,
            confirm=True,
            confirm_user_data=args.yes_user_data,
            started=started,
        )
    except (OSError, ValueError) as error:
        return _failed(args, plan, operation, error)
    _report(args, plan, state=_applied(plan), result=result)
    if not args.json:
        print(
            status_line(
                "success",
                _title(plan),
                f"deleted {len(result.deleted)} path(s)",
            )
        )
    return 0


def recover_command(args: argparse.Namespace) -> int:
    """Converge one journaled removal from its published deletion scope."""
    if args.models is None:
        raise ValueError("Removal recovery requires --models")
    prefix = runtime_prefix().expanduser().resolve()
    models = args.models.expanduser().resolve()
    try:
        state = removal_journal_state(prefix, args.identifier)
        result = recover_removal(
            prefix,
            models,
            args.identifier,
        )
    except (OSError, ValueError) as error:
        return _recovery_failed(args, prefix, models, error)
    document = {
        "schema_version": 1,
        "action": "recover-removal",
        "operation": result.operation,
        "prefix": prefix,
        "models": models,
        "state": "complete" if state == "complete" else "recovered",
        "deleted": [str(path) for path in result.deleted],
        "error": None,
    }
    if args.json:
        print(json.dumps(document, default=str))
    elif document["state"] == "complete":
        print(
            status_line("reused", result.operation, "No pending removal journal; nothing to apply")
        )
    else:
        print(
            status_line(
                "success",
                result.operation,
                f"reconciled {len(result.deleted)} pending path(s)",
            )
        )
    return 0


def _title(plan: RemovalPlan) -> str:
    return "Clean" if plan.categories is not None else "Removal"


def _applied(plan: RemovalPlan) -> str:
    return "cleaned" if plan.categories is not None else "removed"


def _artifact_documents(plan: RemovalPlan) -> list[dict[str, object]]:
    return [
        {
            "path": item.path,
            "kind": item.kind,
            "device": item.device,
            "inode": item.inode,
            "ownership": item.ownership,
        }
        for item in plan.inventory.artifacts
    ]


def _document(
    plan: RemovalPlan,
    *,
    state: str,
    operation: str | None = None,
    result: RemovalResult | None = None,
    error: str | None = None,
) -> dict[str, object]:
    inventory = plan.inventory
    document: dict[str, object] = {
        "schema_version": 1,
        "prefix": inventory.prefix,
        "models": inventory.models,
        "recipe": inventory.recipe,
        "artifacts": _artifact_documents(plan),
        "shared": inventory.shared,
        "user_data": inventory.user_data,
        "state": state,
        "blockers": plan.blockers,
        "space": {
            "logical_bytes": plan.space.logical_bytes,
            "reclaimable_bytes": plan.space.reclaimable_bytes,
        },
        "error": error,
    }
    if plan.categories is not None:
        document["categories"] = plan.categories
        document["excluded"] = tuple(item.path for item in plan.excluded)
    if operation is not None:
        document["operation"] = operation
    if result is not None:
        document["deleted"] = [str(path) for path in result.deleted]
    return document


def _report(
    args: argparse.Namespace,
    plan: RemovalPlan,
    *,
    state: str,
    result: RemovalResult | None = None,
) -> None:
    if args.json:
        operation = result.operation if result is not None else None
        print(
            json.dumps(
                _document(plan, state=state, operation=operation, result=result),
                default=str,
            )
        )
        return
    if state == "preview":
        _preview(plan)
        print("Inventory only; no artifacts changed.")


def _preview(plan: RemovalPlan) -> None:
    inventory = plan.inventory
    print(f"{_title(plan)} inventory for {inventory.recipe} in {inventory.models}")
    for item in inventory.artifacts:
        print(f"  {item.kind}: {item.path}")
    for item in plan.excluded:
        print(f"  outside selected categories: {item.path}")
    for path in inventory.shared:
        print(f"  retained: {path}")
    for path in inventory.user_data:
        print(f"  user data (destructive): {path}")
    space = plan.space
    print(
        f"  space: {space.logical_bytes:,} bytes in scope; estimated reclaimable "
        f"{space.reclaimable_bytes:,} bytes"
    )
    for blocker in plan.blockers:
        print(status_line("blocked", _title(plan), blocker))


def _failed(
    args: argparse.Namespace,
    plan: RemovalPlan,
    operation: str | None,
    error: Exception,
) -> int:
    detail = str(error)
    if args.json:
        print(
            json.dumps(
                _document(
                    plan,
                    state="needs-recovery" if operation is not None else "failed",
                    operation=operation,
                    error=detail,
                ),
                default=str,
            )
        )
        return 1
    print(status_line("error", _title(plan), detail, stream=sys.stderr), file=sys.stderr)
    if "authentication" in detail:
        print(
            status_line(
                "warning",
                _title(plan),
                "authenticate the pinned Docker endpoint with 'authenticate' and retry",
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
    if operation is not None:
        print(
            status_line(
                "warning",
                _title(plan),
                f"reconcile with: recover {operation} --removal --models {plan.inventory.models}",
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
    return 1


def _recovery_failed(
    args: argparse.Namespace,
    prefix: Path,
    models: Path,
    error: Exception,
) -> int:
    detail = str(error)
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "action": "recover-removal",
                    "operation": args.identifier,
                    "prefix": prefix,
                    "models": models,
                    "state": "needs-recovery",
                    "error": detail,
                },
                default=str,
            )
        )
        return 1
    print(status_line("error", "Recovery", detail, stream=sys.stderr), file=sys.stderr)
    return 1
