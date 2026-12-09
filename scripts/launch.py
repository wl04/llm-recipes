#!/usr/bin/env python3
"""Launch prepared recipes and manage their named instances."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import paths
from doctor import diagnose
from launcher import (
    ADAPTER_CAPABILITIES,
    LaunchOptions,
    Recipe,
    dashboard_url,
    discover_recipes,
    gpu_groups,
    instances_command,
    lifecycle_command,
    parse_instances,
    prepare_start,
    refresh_sudo_ticket,
    resolve_launch_options,
    run_command,
    running_command,
    select_image,
    serving_guard,
    start_command,
    start_with_facts,
    status_query_command,
)
from preparation_cli import operation_command, prepare_command
from readiness import NotReadyError, inspect_recipe, require_ready
from recipe_ids import canonical_recipe_id
from removal_safety import REMOVAL_CATEGORIES, plan_removal
from terminal_output import status_line

ROOT = Path(__file__).resolve().parents[1]


def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a command quietly; JSON callers surface stderr themselves."""
    return subprocess.run(command, check=False, capture_output=True, text=True)


def parser() -> argparse.ArgumentParser:
    """Define the CLI without requiring recipe files or Docker access."""
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    commands.add_parser("tui", help="open the terminal dashboard")
    list_command = commands.add_parser(
        "list", help="list recipes and their selected runtime images"
    )
    list_command.add_argument("--json", action="store_true", help="machine-readable output")
    ps_command = commands.add_parser("ps", help="list running launcher instances")
    ps_command.add_argument("--json", action="store_true", help="machine-readable output")
    doctor = commands.add_parser("doctor", help="read-only host and recipe diagnostics")
    doctor.add_argument("--json", action="store_true", help="machine-readable output")
    doctor.add_argument("recipe", help="recipe directory name; see list")
    doctor.add_argument("--models", type=Path, default=paths.data_home())
    doctor.add_argument("--runtime-image", help="Use a local image with the selected runtime lock")
    readiness = commands.add_parser(
        "readiness", help="inspect effective prerequisites for starting"
    )
    readiness.add_argument("recipe", help="recipe directory name; see list")
    readiness.add_argument("--models", type=Path, default=paths.data_home())
    readiness.add_argument(
        "--runtime-image", help="Use a local image with the selected runtime lock"
    )
    readiness.add_argument("--context", type=int)
    readiness.add_argument("--draft", choices=("on", "off"))
    readiness.add_argument("--vision", choices=("on", "off", "cpu"))
    readiness.add_argument("--json", action="store_true", help="machine-readable output")
    prepare = commands.add_parser("prepare", help="preview or execute pinned preparation")
    prepare.add_argument("recipe")
    prepare.add_argument("--models", type=Path, default=paths.data_home())
    prepare.add_argument("--runtime-image")
    prepare.add_argument("--context", type=int)
    prepare.add_argument("--draft", choices=("on", "off"))
    prepare.add_argument("--vision", choices=("on", "off", "cpu"))
    assets = prepare.add_mutually_exclusive_group()
    assets.add_argument("--workflow", help="explicit ComfyUI workflow lock name")
    assets.add_argument("--smoke", action="store_true", help="explicit ComfyUI smoke assets")
    prepare.add_argument("--dry-run", action="store_true")
    prepare.add_argument("--yes", action="store_true", help="approve the preparation plan")
    prepare.add_argument("--json", action="store_true")
    jobs = commands.add_parser("jobs", help="inspect retained preparation jobs")
    jobs.add_argument("identifier", nargs="?")
    jobs.add_argument("--json", action="store_true")
    jobs.add_argument(
        "--serving", action="store_true", help="inspect unresolved container creations"
    )
    recover = commands.add_parser("recover", help="reconcile interrupted lifecycle operations")
    recover.add_argument("identifier")
    sources = recover.add_mutually_exclusive_group()
    sources.add_argument("--direct", action="store_true", help="reconcile a direct Docker writer")
    sources.add_argument("--serving", action="store_true", help="reconcile container creation")
    recover.add_argument("--models", type=Path, help="data root for direct writer recovery")
    recover.add_argument("--json", action="store_true")
    cancel = commands.add_parser("cancel", help="request cancellation of a preparation job")
    cancel.add_argument("identifier")
    commands.add_parser("authenticate", help="reauthenticate for noninteractive Docker commands")
    for action in ("remove", "clean"):
        removal = commands.add_parser(action, help=f"inspect local recipe {action} scope")
        removal.add_argument("recipe")
        removal.add_argument("--models", type=Path, default=paths.data_home())
        removal.add_argument("--dry-run", action="store_true", required=True)
        removal.add_argument("--json", action="store_true")
        if action == "clean":
            removal.add_argument(
                "--artifacts", nargs="+", choices=REMOVAL_CATEGORIES, required=True
            )
    start = commands.add_parser("start")
    start.add_argument("recipe", help="recipe directory name; see list")
    start.add_argument("--name", help="instance name (default: recipe directory name)")
    start.add_argument("--draft", choices=("on", "off"))
    start.add_argument(
        "--vision", choices=("on", "off", "cpu"), help="TabbyAPI: on/off; Strata: cpu/off"
    )
    start.add_argument(
        "--api-monitor", action="store_true", help="enable the Strata API request monitor"
    )
    start.add_argument("--context", type=int)
    start.add_argument("--port", type=int)
    start.add_argument("--models", type=Path, default=paths.data_home())
    start.add_argument("--runtime-image", help="Use a local image with the selected runtime lock")
    start.add_argument(
        "--logs", type=Path, help="persistent directory (default: <models root>/logs/<instance>)"
    )
    start.add_argument("--detach", action="store_true")
    start.add_argument("--dry-run", action="store_true")
    for action in ("status", "logs", "stop"):
        sub = commands.add_parser(action)
        sub.add_argument("instance")
        if action == "status":
            sub.add_argument("--json", action="store_true", help="machine-readable output")
        if action == "logs":
            sub.add_argument("--follow", action="store_true")
    return cli


def _ps(args: argparse.Namespace) -> int:
    """List running launcher instances as a table or as JSON."""
    refresh_sudo_ticket()
    if not args.json:
        return run_command(running_command())
    listing = capture(instances_command())
    if listing.returncode:
        sys.stderr.write(listing.stderr)
        return listing.returncode
    print(json.dumps(parse_instances(listing.stdout), indent=2))
    return 0


def _status(args: argparse.Namespace) -> int:
    """Report one instance as JSON without a Docker table."""
    command = status_query_command(args.instance)
    error = None
    status = "error"
    try:
        refresh_sudo_ticket()
        inspection = capture(command)
        if inspection.returncode:
            error = inspection.stderr.strip() or "Docker status query failed"
        else:
            status = inspection.stdout.strip() or "not-found"
            if status not in {
                "not-found",
                "created",
                "running",
                "paused",
                "restarting",
                "removing",
                "exited",
                "dead",
            }:
                error = f"Unexpected Docker container state: {status!r}"
    except (OSError, ValueError, subprocess.SubprocessError) as failure:
        error = str(failure) or type(failure).__name__
    result = {"instance": args.instance, "status": "error" if error else status}
    if error:
        result["error"] = error
    print(json.dumps(result, indent=2))
    return 1 if error else 0


def _lifecycle(args: argparse.Namespace) -> int:
    """Run ``status``, ``logs``, or ``stop`` as a Docker command."""
    refresh_sudo_ticket()
    return run_command(
        lifecycle_command(args.action, args.instance, getattr(args, "follow", False))
    )


def _list(recipes: dict[str, Recipe], args: argparse.Namespace) -> int:
    """Print available recipes as a table or as JSON."""
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "name": recipe.name,
                        "runtime": recipe.runtime,
                        "adapter": recipe.adapter,
                        "engine": recipe.engine,
                        "engine_version": recipe.engine_version,
                        "engine_source_version": recipe.engine_source_version,
                        "image": recipe.image,
                        "port": recipe.port,
                        **(
                            {"context": recipe.context}
                            if ADAPTER_CAPABILITIES[recipe.adapter].llm_options
                            else {}
                        ),
                    }
                    for recipe in recipes.values()
                ],
                indent=2,
            )
        )
        return 0
    if not recipes:
        print("No launchable recipes found.")
        return 0

    headers = ("RECIPE", "API SERVER", "ENGINE", "PORT", "SELECTED IMAGE")
    rows = []
    for recipe in recipes.values():
        version = recipe.engine_source_version or recipe.engine_version
        engine = f"{recipe.engine} {version}" if version else recipe.engine
        rows.append((recipe.name, recipe.adapter, engine, str(recipe.port), recipe.image))

    width = shutil.get_terminal_size().columns
    widths = [max(map(len, column)) for column in zip(headers, *rows, strict=True)]
    if sum(widths) + 2 * (len(headers) - 1) <= width:
        for row in [headers, *rows]:
            print(
                "  ".join(
                    value.ljust(size) for value, size in zip(row, widths, strict=True)
                ).rstrip()
            )
    else:
        for index, (name, adapter, engine, port, image) in enumerate(rows):
            if index:
                print()
            for line in (
                name,
                f"  API server: {adapter}    Engine: {engine}    Port: {port}",
                f"  Image: {image}",
            ):
                print(textwrap.fill(line, width=width, break_on_hyphens=False))
    return 0


def _doctor(recipe: Recipe, args: argparse.Namespace) -> int:
    """Print read-only diagnostics; the exit status reports whether any check failed."""
    findings = diagnose(recipe, args.models.expanduser().resolve())
    if args.json:
        print(
            json.dumps(
                [
                    {"status": item.status, "name": item.name, "detail": item.detail}
                    for item in findings
                ],
                indent=2,
            )
        )
    else:
        for item in findings:
            print(status_line(item.status, item.name, item.detail, stream=sys.stdout))
        print(
            "Checks use recipe defaults. No GPU execution, image build-pin inspection, "
            "or weight rehashing performed."
        )
    return int(any(item.status == "FAIL" for item in findings))


def _readiness(recipe: Recipe, args: argparse.Namespace) -> int:
    report = inspect_recipe(
        recipe, args.models, context=args.context, draft=args.draft, vision=args.vision
    )
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(
            status_line(report.state, recipe.name, f"Data root: {report.models}", stream=sys.stdout)
        )
        for item in report.findings:
            detail = item.detail
            if item.actions:
                detail += " Separate actions: " + ", ".join(item.actions)
            print(status_line(item.status, f"{item.scope}/{item.id}", detail, stream=sys.stdout))
    return 0 if report.ready else 1


def _start_options(recipe: Recipe, args: argparse.Namespace) -> LaunchOptions:
    """Resolve CLI overrides without inspecting or changing the host."""
    name = args.name if args.name is not None else recipe.name
    models = args.models.expanduser().resolve()
    return resolve_launch_options(
        recipe,
        name=name,
        models=models,
        logs=(args.logs if args.logs is not None else paths.logs_dir(models, name))
        .expanduser()
        .resolve(),
        context=args.context,
        draft=args.draft,
        vision=args.vision,
        port=args.port,
        detached=args.detach,
        api_monitor=args.api_monitor,
    )


def _start(recipe: Recipe, args: argparse.Namespace) -> int:
    """Validate prerequisites before creating runtime directories or a container."""
    options = _start_options(recipe, args)
    uid, gid = os.getuid(), os.getgid()
    # Validate the plan before host-device access or directory creation.
    command = start_command(recipe, options, groups=[], uid=uid, gid=gid)
    if args.dry_run:
        print("# GPU group IDs are resolved from device nodes at launch.")
        print(shlex.join(command))
        return 0
    refresh_sudo_ticket()
    require_ready(recipe, options)
    with serving_guard(recipe, options.models):
        selected = discover_recipes(ROOT / "recipes").get(recipe.name)
        if selected is None or selected.adapter != recipe.adapter:
            raise ValueError(f"Selection changed for {recipe.name}; try again")
        selected = select_image(selected, args.runtime_image)
        options = _start_options(selected, args)
        require_ready(selected, options)
        return _launch_ready(selected, options)


def _launch_ready(recipe: Recipe, options: LaunchOptions) -> int:
    name = options.name
    uid, gid = os.getuid(), os.getgid()
    command = start_command(recipe, options, groups=gpu_groups(), uid=uid, gid=gid)
    prepare_start(recipe, options)
    print(f"Instance: {name}\nPersistent logs: {options.logs}", flush=True)
    if ADAPTER_CAPABILITIES[recipe.adapter].llm_options:
        print(f"API address: http://127.0.0.1:{options.port}/v1 (after model loading)", flush=True)
        print(f"Dashboard: {dashboard_url(recipe.adapter, options.port)}", flush=True)
    else:
        print(f"ComfyUI: {dashboard_url(recipe.adapter, options.port)}", flush=True)
    if options.api_monitor:
        print(f"Request monitor: http://127.0.0.1:{options.port}/api-monitor", flush=True)
    status, warning = start_with_facts(recipe, options, command, run_command)
    if warning:
        print(warning, file=sys.stderr)
    return status


def _remove_preview(args: argparse.Namespace) -> int:
    plan = plan_removal(
        paths.runtime_prefix().expanduser(),
        args.models.expanduser(),
        canonical_recipe_id(args.recipe),
        categories=tuple(args.artifacts) if args.action == "clean" else None,
    )
    inventory, transfers, blockers = plan.inventory, plan.transfers, plan.blockers
    excluded = tuple(item.path for item in plan.excluded)
    category_details = (
        {"categories": plan.categories, "excluded": excluded} if plan.categories is not None else {}
    )
    action = "Clean" if plan.categories is not None else "Removal"
    if args.json:
        print(
            json.dumps(
                {
                    "prefix": inventory.prefix,
                    "models": inventory.models,
                    "recipe": inventory.recipe,
                    "artifacts": [
                        {
                            "path": item.path,
                            "kind": item.kind,
                            "device": item.device,
                            "inode": item.inode,
                            "ownership": item.ownership,
                        }
                        for item in inventory.artifacts
                    ],
                    "shared": inventory.shared,
                    "user_data": inventory.user_data,
                    **category_details,
                    "state": "preview",
                    "blockers": blockers,
                    "transfers": [
                        {
                            "source": item.source,
                            "destination": item.link,
                            "logical_bytes": item.logical_bytes,
                        }
                        for item in transfers
                    ],
                },
                default=str,
            )
        )
    else:
        print(f"{action} inventory for {inventory.recipe} in {inventory.models}")
        for item in inventory.artifacts:
            print(f"  {item.kind}: {item.path}")
        for path in excluded:
            print(f"  outside selected categories: {path}")
        for path in inventory.shared:
            print(f"  retained: {path}")
        for path in inventory.user_data:
            print(f"  user data (destructive): {path}")
        for transfer in transfers:
            print(
                f"  preserve: {transfer.link} from {transfer.source} "
                f"({transfer.logical_bytes:,} bytes)"
            )
        for blocker in blockers:
            print(status_line("blocked", action, blocker))
        print("Inventory only; no artifacts changed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Resolve CLI inputs and invoke reusable launch operations."""
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.action == "tui":
            from tui import main as run_tui

            return run_tui()
        if args.action in {"remove", "clean"}:
            return _remove_preview(args)
        if args.action == "ps":
            return _ps(args)
        if args.action == "status" and args.json:
            return _status(args)
        if args.action in ("jobs", "recover", "cancel", "authenticate"):
            return operation_command(args)
        if args.action not in ("start", "list", "doctor", "readiness", "prepare"):
            return _lifecycle(args)
        recipes = discover_recipes(ROOT / "recipes")
        if args.action == "list":
            return _list(recipes, args)
        args.recipe = canonical_recipe_id(args.recipe)
        if args.recipe not in recipes:
            raise ValueError(f"Unknown recipe: {args.recipe}. Use 'list' to see available recipes.")
        recipe = select_image(recipes[args.recipe], args.runtime_image)
        if args.action == "prepare":
            return prepare_command(recipe, args)
        if args.action == "readiness":
            return _readiness(recipe, args)
        if args.action == "doctor":
            return _doctor(recipe, args)
        return _start(recipe, args)
    except NotReadyError as error:
        print(str(error), file=sys.stderr)
        return 1
    except ValueError as error:
        cli.error(str(error))
    except OSError as error:
        cli.exit(1, f"launch: {error}\n")
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
