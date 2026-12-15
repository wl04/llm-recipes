#!/usr/bin/env python3
"""Install the serving snapshot, runtime environment, and command shims."""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import paths
from command_hints import command_hint
from job_cleanup import require_snapshot_image_admission
from launcher import (
    Recipe,
    apply_runtime_pin,
    discover_recipes,
    refresh_sudo_ticket,
    validate_selection,
    write_json_atomic,
)
from lifecycle_locks import OperationBusy, file_guard
from runtime_selection import Adoption, RuntimePin, SelectionStack, read_selection
from trial_registry import git_common_directory

RUNTIME_INCLUDES = ("scripts", "recipes", "runtimes", "assets", "templates")
RUNTIME_REQUIREMENTS = ("PyYAML==6.0.3", "textual==8.2.8")
COMMANDS = {"llm-recipes": "launch.py", "llm-recipes-baseline": "run_baseline.py"}
IGNORED_DIRECTORIES = shutil.ignore_patterns("__pycache__", "*.pyc", ".venv")


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def log(message: str) -> None:
    print(message, flush=True)


def run_process(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=120)


def running_instances() -> list[str]:
    """Launcher-managed container names, including interrupted starts and stopped containers."""
    probe = run_process(
        [
            "sudo",
            "-n",
            "docker",
            "ps",
            "--all",
            "--filter",
            "label=io.llm-recipes.managed=true",
            "--format",
            "{{.Names}}",
        ]
    )
    if probe.returncode:
        detail = probe.stderr.strip() or "docker inspection failed"
        raise RuntimeError(
            f"cannot check launcher containers ({detail}); check Docker and sudo access"
        )
    return [name for name in probe.stdout.splitlines() if name.strip()]


def repository_revision(root: Path) -> tuple[str | None, bool | None]:
    """Return the source commit and dirty state; unavailable values are unknown."""
    revision = run_process(["git", "-C", str(root), "rev-parse", "HEAD"])
    if revision.returncode:
        return None, None
    status = run_process(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"]
    )
    return revision.stdout.strip(), None if status.returncode else bool(status.stdout.strip())


def build_snapshot(root: Path, destination: Path) -> None:
    """Copy the runtime trees and stamp the snapshot into ``destination``."""
    commit, dirty = repository_revision(root)
    try:
        trial_registry = str(git_common_directory(root))
    except ValueError:
        if commit is not None:
            raise
        trial_registry = None
    destination.mkdir(parents=True)
    for name in RUNTIME_INCLUDES:
        source = root / name
        if source.is_dir():
            shutil.copytree(source, destination / name, ignore=IGNORED_DIRECTORIES)
    stamp = {
        "repo_commit": commit,
        "repo_dirty": dirty,
        "trial_registry": trial_registry,
        "source_checkout": str(root.resolve()) if commit is not None else None,
        "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "version": "2",
        "runtime_selection": 1,
        "comfyui_data_guard": True,
    }
    (destination / "VERSION").write_text(json.dumps(stamp, indent=2) + "\n")


def create_venv(venv: Path, base_python: str) -> None:
    """Create the runtime venv with its dependencies, preferring ``uv`` when present."""
    if shutil.which("uv"):
        made = run_process(["uv", "venv", str(venv), "--python", base_python])
        if made.returncode == 0:
            installed = run_process(
                [
                    "uv",
                    "pip",
                    "install",
                    "--quiet",
                    "--python",
                    str(venv / "bin/python"),
                    *RUNTIME_REQUIREMENTS,
                ]
            )
            if installed.returncode:
                detail = installed.stderr.strip() or installed.stdout.strip()
                raise RuntimeError(f"runtime dependency install failed: {detail}")
            return
    created = run_process([base_python, "-m", "venv", str(venv)])
    if created.returncode:
        detail = created.stderr.strip() or created.stdout.strip()
        raise RuntimeError(f"venv creation failed: {detail}")
    installed = run_process([str(venv / "bin/pip"), "install", "--quiet", *RUNTIME_REQUIREMENTS])
    if installed.returncode:
        raise RuntimeError(f"runtime dependency install failed: {installed.stderr.strip()}")


def runtime_environment(prefix: Path) -> Path:
    """Reuse an environment at its permanent path for this Python and dependency set."""
    identity = json.dumps([sys.executable, sys.version, RUNTIME_REQUIREMENTS])
    key = hashlib.sha256(identity.encode()).hexdigest()[:16]
    environment = prefix / "environments" / key
    ready = environment / ".ready"
    if not ready.is_file():
        if environment.exists():
            shutil.rmtree(environment)
        environment.parent.mkdir(parents=True, exist_ok=True)
        create_venv(environment, sys.executable)
        ready.touch()
    return environment


def development_python() -> Path:
    """Reuse the installer's interpreter only if it can run the installed commands."""
    if sys.executable:
        python = Path(sys.executable).absolute()
        probe = run_process([str(python), "-P", "-c", "import textual, yaml"])
        if probe.returncode == 0:
            return python
    raise RuntimeError(
        "--skip-deps requires an interpreter with PyYAML and Textual; "
        "run the installer with the development virtual environment or omit --skip-deps"
    )


def validate_shims(prefix: Path) -> None:
    """Refuse to replace commands owned by another installation or tool."""
    for name in COMMANDS:
        shim = prefix / "bin" / name
        if shim.is_symlink() or (shim.exists() and not shim.is_file()):
            raise RuntimeError(f"refusing to overwrite non-file shim: {shim}")
        link = Path.home() / ".local/bin" / name
        if link.is_symlink():
            if link.readlink() != prefix / "bin" / name:
                raise RuntimeError(f"refusing to replace unrelated command: {link}")
        elif link.exists():
            raise RuntimeError(f"refusing to replace unrelated command: {link}")


def write_shims(prefix: Path, runtime_python: Path) -> None:
    """Write quoted command shims and link them into the user's PATH."""
    validate_shims(prefix)
    bin_dir = prefix / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    # The suffix preserves trailing whitespace when parsing the environment value.
    quoted_prefix = shlex.quote(f"{prefix}/.")
    environment = f"export {paths.RUNTIME_PREFIX_ENV}={quoted_prefix}"
    for shim, script in COMMANDS.items():
        path = bin_dir / shim
        command = shlex.join([str(runtime_python), str(prefix / "app/scripts" / script)])
        path.write_text(f'#!/bin/sh\n{environment}\nexec {command} "$@"\n')
        path.chmod(0o755)
    user_bin = Path.home() / ".local/bin"
    user_bin.mkdir(parents=True, exist_ok=True)
    for shim in COMMANDS:
        link = user_bin / shim
        if link.is_symlink():
            link.unlink()
        link.symlink_to(bin_dir / shim)


def _promote_pin(
    pin: RuntimePin, *, canonical: Recipe, incoming: Recipe, app: Path, staging: Path
) -> RuntimePin:
    apply_runtime_pin(canonical, app, pin)
    installed = replace(pin, source="installed")
    try:
        apply_runtime_pin(incoming, staging, installed)
    except OSError, ValueError:
        if pin.source == "installed":
            raise
        return pin
    return installed


@dataclass(frozen=True)
class SelectionPromotion:
    stack: SelectionStack
    promoted_entries: tuple[Adoption, ...]


def selection_promotions(staging: Path, prefix: Path) -> dict[Path, SelectionPromotion]:
    """Rebase verified matching releases onto the new snapshot, retaining history and image IDs."""
    registry = prefix / "selections"
    if registry.is_symlink() or (registry.exists() and not registry.is_dir()):
        raise ValueError(f"Invalid runtime selection directory: {registry}")
    app = prefix / "app"
    updates: dict[Path, SelectionPromotion] = {}
    for path in sorted(registry.glob("*.json")):
        stack = read_selection(prefix, path.stem)
        if stack is None:
            continue
        name = stack.recipe
        try:
            canonical = discover_recipes(app / "recipes", local=False, name=name)[name]
            incoming = discover_recipes(staging / "recipes", local=False, name=name)[name]
            validate_selection(canonical, app, stack)
            validate_selection(incoming, staging, stack)

            promote = partial(
                _promote_pin, canonical=canonical, incoming=incoming, app=app, staging=staging
            )
            replacement = replace(
                stack,
                baseline=promote(stack.baseline),
                entries=tuple(replace(entry, pin=promote(entry.pin)) for entry in stack.entries),
            )
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot preserve verified selection for {name}: {error}") from error
        if replacement != stack:
            promoted = tuple(
                entry
                for previous, entry in zip(stack.entries, replacement.entries, strict=True)
                if previous.pin.source != entry.pin.source
            )
            updates[path] = SelectionPromotion(replacement, promoted)
    return updates


def activate_snapshot(
    prefix: Path, selections: dict[Path, SelectionStack], runtime_python: Path
) -> None:
    """Publish staged code and shims, restoring the active installation on failure."""
    app, previous = prefix / "app", prefix / "app.prev"
    bin_dir = prefix / "bin"
    links = {
        Path.home() / ".local/bin" / name: (prefix / "bin" / name)
        for name in COMMANDS
        if (Path.home() / ".local/bin" / name).is_symlink()
    }
    with tempfile.TemporaryDirectory(prefix=".shims-", dir=prefix) as temporary:
        backup = Path(temporary) / "bin"
        if bin_dir.exists():
            shutil.copytree(bin_dir, backup, symlinks=True)
        for selection in selections:
            shutil.copyfile(selection, Path(temporary) / selection.name)
        had_app = app.exists()
        if had_app:
            if previous.exists():
                shutil.rmtree(previous)
            app.rename(previous)
        try:
            (prefix / "app.new").rename(app)
            write_shims(prefix, runtime_python)
            for selection, stack in selections.items():
                write_json_atomic(selection, stack.record())
        except BaseException:  # Roll back interruptions as well as errors, then re-raise.
            for selection in selections:
                saved = Path(temporary) / selection.name
                if saved.exists():
                    saved.rename(selection)
            if app.exists():
                shutil.rmtree(app)
            if had_app:
                previous.rename(app)
            if bin_dir.exists():
                shutil.rmtree(bin_dir)
            if backup.exists():
                shutil.copytree(backup, bin_dir, symlinks=True)
            for name in COMMANDS:
                link = Path.home() / ".local/bin" / name
                if link.is_symlink():
                    link.unlink()
                if link in links:
                    link.symlink_to(links[link])
            raise


def install(root: Path, prefix: Path, *, force: bool, with_dependencies: bool) -> int:
    """Serialize snapshot preparation and activate it with rollback on failure."""
    root = root.resolve()
    data_home = paths.data_home()
    data_root = data_home.resolve()
    model_recipes = (data_root / paths.RECIPES_SUBPATH).resolve()
    for name in RUNTIME_INCLUDES:
        source = (root / name).resolve()
        if (
            data_root.is_relative_to(source)
            or model_recipes.is_relative_to(source)
            or source.is_relative_to(model_recipes)
        ):
            raise ValueError(
                f"model data root {data_home} overlaps checkout {root}; "
                "move the checkout or set LLM_RECIPES_HOME to a separate location"
            )
    prefix = prefix.expanduser().resolve()
    with ExitStack() as guards:
        try:
            guards.enter_context(file_guard(prefix / ".install.lock", exclusive=True))
        except OperationBusy as error:
            raise RuntimeError("another installation is in progress") from error
        validate_shims(prefix)
        if not force and (instances := running_instances()):
            log(
                command_hint(
                    "Resolve these recipe containers before installing",
                    ["sudo", "docker", "container", "inspect", *instances],
                    stream=sys.stdout,
                )
            )
            return 1
        runtime_python = (
            prefix / "app/.venv/bin/python" if with_dependencies else development_python()
        )
        staging = prefix / "app.new"
        if staging.exists():
            shutil.rmtree(staging)
        try:
            build_snapshot(root, staging)
            require_snapshot_image_admission(prefix, staging)
            if with_dependencies:
                (staging / ".venv").symlink_to(
                    runtime_environment(prefix), target_is_directory=True
                )
            stamp = json.loads((staging / "VERSION").read_text())
            promotions = selection_promotions(staging, prefix)
            activate_snapshot(
                prefix,
                {path: promotion.stack for path, promotion in promotions.items()},
                runtime_python,
            )
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        for promotion in promotions.values():
            for entry in promotion.promoted_entries:
                log(
                    f"{promotion.stack.recipe}: promoted {entry.pin.runtime} from {entry.trial} "
                    "to the installed snapshot"
                )
        revision = stamp["repo_commit"] or "unknown commit"
        log(f"installed snapshot of {revision} into {prefix / 'app'}")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("install", help="copy the runtime snapshot and refresh shims")
    setup.add_argument("--force", action="store_true", help="swap even while instances run")
    setup.add_argument(
        "--skip-deps", action="store_true", help="reuse this Python environment (development use)"
    )
    args = parser.parse_args(argv)
    prefix = paths.runtime_prefix()
    try:
        if not args.force:
            try:
                refresh_sudo_ticket()
            except ValueError as error:
                raise RuntimeError(str(error)) from error
        return install(repo_root(), prefix, force=args.force, with_dependencies=not args.skip_deps)
    except subprocess.TimeoutExpired as error:
        command = shlex.join(error.cmd) if isinstance(error.cmd, list) else str(error.cmd)
        print(
            f"install: command timed out after {error.timeout}s: {command}; "
            "check the command's availability or network access and retry",
            file=sys.stderr,
        )
        return 1
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"install: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
