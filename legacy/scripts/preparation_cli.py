"""Human and machine presentation of launcher preparation operations."""

import argparse
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from launcher import Recipe, refresh_sudo_ticket
from paths import data_home, runtime_prefix
from preparation_jobs import job_directory, read_job
from preparation_recovery import iter_jobs, reconcile_job, request_cancel
from preparation_runner import StageCancelled, StageFailed
from recipe_preparation import RecipePreparationPlan, plan_recipe_preparation, prepare_recipe
from serving_engines import reconcile_serving_create, serving_creations
from terminal_output import status_line
from writer_intents import reconcile_writer


def print_plan(plan: RecipePreparationPlan) -> None:
    selection = plan.selection
    print(status_line("step", selection.recipe, f"{selection.image} · {selection.models}"))
    print(
        f"Runtime: {selection.runtime_directory}; context {selection.context}; "
        f"draft {selection.draft}; vision {selection.vision}"
    )
    if selection.assets:
        print(f"Selected assets: {', '.join(selection.assets)}")
    for step in plan.stages:
        space = "unknown" if step.peak_bytes is None else f"{step.peak_bytes:,} bytes"
        print(
            status_line(
                "step",
                step.name,
                f"network: {'yes' if step.network else 'no'}; "
                f"GPU: {'yes' if step.gpu else 'no'}; peak extra disk: {space}",
            )
        )
        for file in step.files:
            print(f"  {file}")
    for warning in plan.warnings:
        print(status_line("warning", "Preparation", warning))
    for blocker in plan.blockers:
        print(status_line("blocked", "Preparation", blocker))
    if not plan.stages and not plan.blockers:
        print(status_line("reused", "Preparation", "No missing selected artifacts"))


def prepare_command(recipe: Recipe, args: argparse.Namespace) -> int:
    asset = (
        "smoke"
        if args.smoke
        else f"workflow:{args.workflow}"
        if args.workflow is not None
        else None
    )
    plan = plan_recipe_preparation(
        recipe, args.models, context=args.context, draft=args.draft, vision=args.vision, asset=asset
    )
    if not args.json:
        print_plan(plan)
    if args.dry_run or plan.blockers or not plan.stages:
        if args.json:
            print(json.dumps(plan.as_dict(), indent=2))
        return int(bool(plan.blockers))
    if not args.yes:
        if args.json or not sys.stdin.isatty():
            raise ValueError("Noninteractive preparation requires --yes after reviewing the plan")
        if input("Execute this preparation plan? [y/N] ").strip().lower() not in {"y", "yes"}:
            return 1

    directory: Path | None = None

    def started(job: Path) -> None:
        nonlocal directory
        directory = job
        if not args.json:
            print(status_line("step", f"Job {job.name}", f"Stage logs: {job}"), flush=True)

    def progress(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    error: str | None = None
    status = 0
    readiness = None
    try:
        _, readiness = prepare_recipe(
            plan, progress=None if args.json else progress, started=started
        )
    except StageCancelled as failure:
        error, status = str(failure), 130
    except KeyboardInterrupt:
        error, status = "Interrupted; inspect the job and reconcile before retrying.", 130
    except (StageFailed, ValueError, OSError, subprocess.SubprocessError) as failure:
        error, status = str(failure), 1
    record = read_job(directory).as_dict() if directory is not None else None
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "job": record,
                    "readiness": readiness,
                    "log_directory": str(directory) if directory else None,
                    "error": error,
                }
            )
        )
    elif error is None:
        print(status_line("success", "Preparation", f"Verified; readiness: {readiness}"))
    else:
        print(status_line("error", "Preparation", error, stream=sys.stderr), file=sys.stderr)
        if directory is not None:
            print(
                f"Inspect job with 'jobs {directory.name}' or reconcile it with 'recover'.",
                file=sys.stderr,
            )
    return status


def _recover_direct(args: argparse.Namespace) -> int:
    models = (args.models if args.models is not None else data_home()).expanduser().resolve()
    result = {"schema_version": 1, "operation": args.identifier, "models": str(models)}
    try:
        reconcile_writer(models, args.identifier)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if args.json:
            print(json.dumps({**result, "error": str(error), "reconciled": False}))
        else:
            print(status_line("error", "Recovery", str(error), stream=sys.stderr), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({**result, "reconciled": True}))
    else:
        print(status_line("success", args.identifier, "Direct writer reconciled"))
    return 0


def _serving_operation(args: argparse.Namespace, prefix: Path) -> int:
    identifier = args.identifier
    try:
        if args.action == "jobs":
            pending = [
                item
                for item in serving_creations(prefix)
                if identifier is None or item.operation == identifier
            ]
            if args.json:
                print(json.dumps([{"schema_version": 1, **asdict(item)} for item in pending]))
            elif pending:
                for item in pending:
                    print(
                        status_line(
                            "warning", item.operation, f"Creation unresolved: {item.endpoint}"
                        )
                    )
            else:
                print("No unresolved serving creations.")
            return 0
        if args.models is not None:
            raise ValueError("--models requires --direct")
        container = reconcile_serving_create(
            prefix, identifier, confirm_not_created=args.confirm_not_created
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.strip() or detail
        if args.json:
            print(json.dumps({"schema_version": 1, "operation": identifier, "error": detail}))
        else:
            print(
                status_line("error", "Serving recovery", detail, stream=sys.stderr),
                file=sys.stderr,
            )
        return 1
    if args.json:
        print(json.dumps({"schema_version": 1, "operation": identifier, "container_id": container}))
    elif container is None:
        print(status_line("success", identifier, "No container created; record retired"))
    else:
        print(status_line("success", identifier, f"Creation verified: {container}"))
    return 0


def operation_command(args: argparse.Namespace) -> int:
    if args.action == "authenticate":
        if not sys.stdin.isatty():
            raise ValueError("Authenticate requires an interactive terminal")
        refresh_sudo_ticket()
        return 0
    prefix = runtime_prefix().expanduser().resolve()
    if args.action in {"jobs", "recover"} and args.serving:
        return _serving_operation(args, prefix)
    identifier = args.identifier
    if args.action == "cancel":
        directory = job_directory(prefix, identifier)
        request_cancel(directory)
        print(
            status_line("warning", identifier, "Cancellation requested if active; check job status")
        )
        return 0
    if args.action == "recover":
        if args.direct:
            return _recover_direct(args)
        if args.models is not None:
            raise ValueError("--models requires --direct")
        directory = job_directory(prefix, identifier)
        try:
            records = [(directory, reconcile_job(prefix, identifier))]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            if args.json:
                try:
                    retained = read_job(directory).as_dict()
                except OSError, ValueError:
                    retained = None
                print(json.dumps({"error": str(error), "job": retained, "schema_version": 1}))
            else:
                print(
                    status_line("error", "Recovery", str(error), stream=sys.stderr), file=sys.stderr
                )
            return 1
    elif identifier:
        directory = job_directory(prefix, identifier)
        records = [(directory, read_job(directory))]
    else:
        records = list(iter_jobs(prefix))
    if args.json:
        print(
            json.dumps(
                [
                    {"log_directory": str(directory), **record.as_dict()}
                    for directory, record in records
                ],
                indent=2,
            )
        )
    else:
        for directory, record in records:
            style = {"completed": "success", "failed": "error", "needs-recovery": "warning"}
            print(
                status_line(
                    style.get(record.state, "step"),
                    record.identifier,
                    f"{record.selection.recipe}: {record.state}; logs: {directory}",
                )
            )
            for step in record.stages:
                print(f"  {step.name}: {step.state}" + (f" — {step.error}" if step.error else ""))
        if not records:
            print("No preparation jobs.")
    return 0
