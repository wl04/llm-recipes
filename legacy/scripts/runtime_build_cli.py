"""Command-line review, approval and recovery for standalone runtime builds."""

import argparse
import json
import subprocess
import sys
import tarfile
from dataclasses import asdict
from pathlib import Path

from command_hints import command_hint
from runtime_build_jobs import (
    BuildJob,
    BuildScope,
    approve_runtime_build,
    cancel_runtime_build,
    read_runtime_build,
    reconcile_runtime_build,
    run_runtime_build,
    runtime_build_prefix,
    runtime_build_status,
)
from runtime_build_plan import (
    FAMILIES,
    MAX_PLAN_BYTES,
    RuntimeBuildPlan,
    plan_exact_build,
    plan_latest_build,
    review_trial_installation,
)
from runtime_trial_cli import runtime_trial_command_line


def add_runtime_build_arguments(parser: argparse.ArgumentParser) -> None:
    """Describe the explicit lookup and job operations without loading any recipe."""
    parser.add_argument("--source", required=True, type=Path, help="Exact source checkout root")
    parser.add_argument("--prefix", type=Path, help="Installation and job prefix")
    commands = parser.add_subparsers(dest="build_action", required=True)
    plan = commands.add_parser("plan", help="Print a read-only JSON preview for approval")
    plan.add_argument("family", choices=FAMILIES)
    selection = plan.add_mutually_exclusive_group(required=True)
    selection.add_argument("--release", help="Exact tracked release ID (default for family base)")
    selection.add_argument(
        "--latest", action="store_true", help="Resolve the latest compatible release"
    )
    plan.add_argument(
        "--variant", help="Tracked baseline release ID or default (required with --latest)"
    )
    plan.add_argument("--rocm", help="Require this ROCm version during latest lookup")
    plan.add_argument(
        "--pytorch", help="Require an ExLlamaV3 Torch version or current during latest lookup"
    )
    plan.add_argument("--max-jobs", type=int, default=4, help="Build parallelism (default: 4)")
    review = commands.add_parser(
        "review", help="Show sources, held pins and resources from a preview"
    )
    review.add_argument("preview", type=Path)
    apply = commands.add_parser(
        "apply", help="Run the exact reviewed preview; do not resolve again"
    )
    apply.add_argument("preview", type=Path)
    apply.add_argument(
        "--plan-sha256", required=True, help="Copy the plan_sha256 printed by review"
    )
    apply.add_argument(
        "--yes", action="store_true", required=True, help="Approve this saved preview"
    )
    for action, description in (
        ("status", "Read job state and log path"),
        ("retry", "Run an approved, failed or cancelled job with the same plan"),
        ("cancel", "Request cancellation of this job's current attempt"),
        ("reconcile", "Check durable evidence and finalize an interrupted attempt"),
    ):
        command = commands.add_parser(action, help=description)
        command.add_argument("job", help="Job ID from apply")


def _scope(args: argparse.Namespace, application: Path) -> BuildScope:
    prefix = runtime_build_prefix(application, args.prefix)
    return BuildScope(args.source.expanduser().resolve(), prefix)


def _preview(args: argparse.Namespace, scope: BuildScope) -> RuntimeBuildPlan:
    if args.latest:
        if args.variant is None:
            raise ValueError("--latest requires --variant (use default for the family base)")
        return plan_latest_build(
            scope.checkout,
            scope.prefix,
            args.family,
            args.variant,
            rocm=args.rocm,
            pytorch=args.pytorch,
            max_jobs=args.max_jobs,
        )
    if any(value is not None for value in (args.variant, args.rocm, args.pytorch)):
        raise ValueError("--variant, --rocm and --pytorch apply only to --latest")
    return plan_exact_build(
        scope.checkout, scope.prefix, args.family, args.release, max_jobs=args.max_jobs
    )


def _read_preview(path: Path, scope: BuildScope) -> RuntimeBuildPlan:
    with path.open("rb") as file:
        plan = RuntimeBuildPlan.from_json(file.read(MAX_PLAN_BYTES + 1))
    if (plan.source.checkout, plan.prefix) != (scope.checkout, scope.prefix):
        raise ValueError("Preview does not match --source and --prefix")
    return plan


def _show_job(scope: BuildScope, job: BuildJob) -> None:
    result = asdict(job)
    result.pop("created_at")  # Preserve the build-runtime JSON contract.
    if job.attempt is not None:
        result["log"] = str(job.attempt_directory(scope) / "build.log")
    print(json.dumps(result, indent=2))


def _show_trial_handoff(scope: BuildScope, job: BuildJob) -> None:
    if job.state != "succeeded":
        return
    try:
        plan, _ = read_runtime_build(scope, job.identifier)
        installed = review_trial_installation(plan)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Runtime trial prerequisite: {error}", file=sys.stderr)
        application = scope.prefix / "app"
        if not application.exists() and not application.is_symlink():
            print(
                command_hint(
                    "After installing the matching checkout, get the handoff for this job",
                    [
                        str(scope.prefix / "bin/llm-recipes"),
                        "build-runtime",
                        "--source",
                        str(scope.checkout),
                        "--prefix",
                        str(scope.prefix),
                        "status",
                        job.identifier,
                    ],
                    stream=sys.stderr,
                ),
                file=sys.stderr,
            )
        return
    verification = None if installed.matches_build(plan) else installed
    message = (
        "Choose RECIPE and DATA_ROOT, then verify this build for that recipe"
        if verification is None
        else "Choose RECIPE and DATA_ROOT, then run fresh verification of the existing image"
    )
    print(
        command_hint(
            message,
            runtime_trial_command_line(
                plan, job, "attach", recipe="RECIPE", models="DATA_ROOT", verification=verification
            ),
            stream=sys.stderr,
        ),
        file=sys.stderr,
    )
    if verification is None and plan.installation_stamp is None:
        print(
            "If this build was attached before a reinstall, open Runtimes → Build jobs "
            "and review the recipe to start fresh verification.",
            file=sys.stderr,
        )


def _progress(chunk: str) -> None:
    print(chunk, end="", file=sys.stderr, flush=True)


def runtime_build_command(args: argparse.Namespace, *, application: Path) -> int:
    """Dispatch before recipe discovery; stdout remains machine-readable."""
    try:
        scope = _scope(args, application)
        action = args.build_action
        if action == "plan":
            print(_preview(args, scope).to_json().decode())
            return 0
        if action in {"apply", "review"}:
            plan = _read_preview(args.preview, scope)
            if action == "review":
                print(json.dumps({"plan_sha256": plan.fingerprint, **plan.review()}, indent=2))
                return 0
            if args.plan_sha256 != plan.fingerprint:
                raise ValueError("Preview does not match the reviewed --plan-sha256")
            job = approve_runtime_build(plan)
            print(f"Runtime build job: {job.identifier}", file=sys.stderr, flush=True)
            job = run_runtime_build(scope, job.identifier, progress=_progress)
        elif action == "retry":
            job = run_runtime_build(scope, args.job, progress=_progress)
        elif action == "cancel":
            cancel_runtime_build(scope, args.job)
            print(json.dumps({"identifier": args.job, "cancellation_requested": True}))
            return 0
        elif action == "reconcile":
            job = reconcile_runtime_build(scope, args.job)
        else:
            job = runtime_build_status(scope, args.job)
        _show_job(scope, job)
        _show_trial_handoff(scope, job)
        return int(action != "status" and job.state in {"failed", "cancelled"})
    except (
        KeyError,
        OSError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        print(f"build-runtime: {error}", file=sys.stderr)
        return 1
