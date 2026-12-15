#!/usr/bin/env python3
"""Download pinned artifacts and convert the DFlash2 draft inside the recipe image."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import exl3_layout
import gpu

RUNTIME = Path(__file__).resolve().parents[1]
sys.path.extend(("/repo-scripts", str(RUNTIME.parent.parent / "scripts")))

from atomic_rename import rename_without_replacement  # noqa: E402
from exl3_artifacts import (  # noqa: E402 - shared scripts bind
    check_conversion,
    check_locked_file,
    check_source_preparation,
    conversion_matches,
    conversion_path,
    create_writable_paths,
    digest,
    inspect_source,
    locked_files,
    prepared_root,
    record_source_preparation,
    source_path,
)
from model_artifacts import artifact_path, stage_files, staged_preparation  # noqa: E402
from paths import create_managed_directory  # noqa: E402

if TYPE_CHECKING:
    from model_artifacts import FileRecord


def write_json(path: Path, value: Any) -> None:  # noqa: ANN401 - JSON document
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def _fetch_missing(
    destination: Path, spec: dict[str, Any], missing: list[str]
) -> dict[str, dict[str, int]]:
    from huggingface_hub import hf_hub_download  # pyright: ignore[reportMissingImports]

    records = locked_files(spec)
    create_managed_directory(destination)
    published = {}
    with tempfile.TemporaryDirectory(prefix=".exl3-download-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        for name in missing:
            file = Path(
                hf_hub_download(spec["repo_id"], name, revision=spec["revision"], local_dir=stage)
            )
            if file != artifact_path(stage, name):
                raise ValueError(f"Hub download escaped staging: {file}")
        checked = []
        for name in missing:
            file = artifact_path(stage, name)
            original = file.stat()
            identity = check_locked_file(file, records[name], verify=True)
            checked.append((name, file, original, identity))
        descriptor = os.open(destination.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name, file, original, identity in checked:
                final = artifact_path(destination, name)
                before = artifact_path(stage, name).stat()
                if (
                    not os.path.samestat(original, before)
                    or before.st_ctime_ns != identity["ctime_ns"]
                    or check_locked_file(file, records[name], verify=False) != identity
                ):
                    raise ValueError(f"Verified staged file changed before publication: {file}")
                rename_without_replacement(
                    descriptor, f"{stage.name}/{name}", f"{destination.name}/{name}"
                )
                after = final.stat()
                observed = check_locked_file(final, records[name], verify=True)
                # Rename changes ctime, but must preserve the inode, size and mtime.
                if (
                    not os.path.samestat(before, after)
                    or after.st_ctime_ns != observed["ctime_ns"]
                    or observed["mtime_ns"] != identity["mtime_ns"]
                ):
                    raise ValueError(f"Verified staged file changed during publication: {final}")
                published[name] = observed
        finally:
            os.close(descriptor)
    return published


def prepare_downloads(
    root: Path,
    prepared: Path,
    lock: dict[str, Any],
    build: dict[str, Any],
    *,
    use_draft: bool = True,
    approved: Collection[str],
) -> None:
    """Verify restored files before fetching only missing, approved source artifacts."""
    specs = [lock["target"]]
    if use_draft and not conversion_is_prepared(prepared, lock, build):
        specs.append(lock["draft"])
    plans = []
    for spec in specs:
        folder = source_path(root, spec)
        identities, missing = inspect_source(folder, spec, verify=True, allow_missing=True)
        if any(f"{folder.name}/{name}" not in approved for name in missing):
            raise ValueError(f"EXL3 source plan changed; unapproved missing files in {folder}")
        plans.append((spec, folder, identities, missing))
    for spec, folder, verified, missing in plans:
        identities = {**verified, **(_fetch_missing(folder, spec, missing) if missing else {})}
        current, _ = inspect_source(folder, spec, verify=False)
        if current != identities:
            raise ValueError(f"EXL3 source changed during preparation: {folder}")
        record_source_preparation(prepared, spec, identities)
        print(f"Verified locked EXL3 source: {folder}", flush=True)


def conversion_is_prepared(prepared: Path, lock: dict[str, Any], build: dict[str, Any]) -> bool:
    """Rehash a compatible converted draft; missing output is false, invalid output raises."""
    output = conversion_path(prepared, lock)
    try:
        output.stat()
    except FileNotFoundError:
        return False
    check_conversion(prepared, lock, build, verify=True)
    return True


def prepare_target(
    root: Path, prepared: Path, spec: dict[str, Any], *, verify: bool = False
) -> None:
    if not verify:
        try:
            check_source_preparation(root, prepared, spec)
        except FileNotFoundError, ValueError:
            pass
        else:
            return
    target = source_path(root, spec)
    identities, _ = inspect_source(target, spec, verify=True)
    record_source_preparation(prepared, spec, identities)


def quantize(root: Path, prepared: Path, lock: dict[str, Any], build: dict[str, Any]) -> None:
    """Reuse a verified draft or publish a conversion from owned, restartable staging."""
    prepare_target(root, prepared, lock["target"])
    if conversion_is_prepared(prepared, lock, build):
        print(f"Verified existing converted draft: {prepared}", flush=True)
        return
    output = conversion_path(prepared, lock)
    legacy_work = artifact_path(prepared, lock["conversion"]["work_directory"])
    try:
        legacy_work.stat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError(f"Unowned conversion workspace requires recovery: {legacy_work}")
    owner = {"models": lock, "image": build, "operation": "exl3-draft"}
    with staged_preparation(output, owner) as stage:
        workspace = stage / "conversion"
        _convert(root, workspace, lock, build)
        draft = artifact_path(workspace, lock["conversion"]["directory"])
        receipt = exl3_layout.read_object(artifact_path(draft, "prepared.json"))
        records = checked_records(draft, receipt, verify=True)
        if {"preparing.json", "conversion"} & set(records):
            raise ValueError("Converter produced a reserved staging filename")
        write_json(
            draft / "prepared.json", {**receipt, "target": lock["target"], "inventory": records}
        )
        for path in draft.iterdir():
            path.rename(stage / path.name)
        try:
            shutil.rmtree(workspace)
        except OSError as error:
            raise ValueError(
                f"Cannot clear conversion workspace at {workspace}: {error}"
            ) from error
    print(f"Published converted draft: {output}", flush=True)


def _convert(root: Path, prepared: Path, lock: dict[str, Any], build: dict[str, Any]) -> None:
    source = source_path(root, lock["draft"])
    output = conversion_path(prepared, lock)
    work = artifact_path(prepared, lock["conversion"]["work_directory"])
    for path in (output, work):
        if path.exists():
            raise RuntimeError(f"Refusing to overwrite {path}")
    inspect_source(source, lock["draft"], verify=True)
    prepared.mkdir(parents=True, exist_ok=True)

    from exllamav3.conversion.convert_model import main, parser, prepare  # pyright: ignore[reportMissingImports]

    device, _ = gpu.selected_device()
    arguments = [
        "-i",
        str(source),
        "-o",
        str(output),
        "-w",
        str(work),
        "-d",
        str(device),
        *lock["conversion"]["arguments"],
    ]
    print(f"Converter arguments: {arguments}", flush=True)
    args, state, ok, error = prepare(parser.parse_args(arguments))
    if not ok:
        raise RuntimeError(error)
    main(args, state)
    # Upstream's CLI can return success after a preparation error; call its API
    # above and validate the resulting artifacts before writing completion metadata.
    exl3_layout.read_object(output / "config.json")
    weights = list(output.glob("*.safetensors"))
    if not weights or any(path.stat().st_size == 0 for path in weights):
        raise RuntimeError("Converter produced no complete weight files")
    index = output / "model.safetensors.index.json"
    if index.exists():
        for filename in set(exl3_layout.read_object(index)["weight_map"].values()):
            if not (output / filename).is_file():
                raise RuntimeError(f"Missing converted shard: {filename}")
    files = [path for path in output.iterdir() if path.is_file() and path.name != "prepared.json"]
    write_json(
        output / "prepared.json",
        {
            "source": lock["draft"],
            "build": build,
            "arguments": arguments,
            "sha256": {path.name: digest(path) for path in files},
        },
    )
    print(f"Converted draft: {output}", flush=True)
    print(f"Weight size: {sum(path.stat().st_size for path in weights) / 1024**3:.3f} GiB")


def checked_records(
    folder: Path, manifest: dict[str, Any], *, verify: bool
) -> dict[str, FileRecord]:
    from model_artifacts import inventory, verify_inventory

    checksums = manifest["sha256"]
    exl3_layout.check_inventory(folder, set(checksums))
    recorded: dict[str, FileRecord] | None = manifest.get("inventory")
    if recorded is None:
        recorded = inventory(folder, sorted(checksums))
    else:
        verify_inventory(folder, recorded, verify=verify)
    if checksums != {name: row["sha256"] for name, row in recorded.items()}:
        raise ValueError(f"EXL3 checksum mismatch: {folder}")
    return recorded


def prepare_local(
    root: Path,
    prepared: Path,
    donor_key: str,
    lock: dict[str, Any],
    build: dict[str, Any],
    *,
    use_draft: bool = True,
    allow_copy: bool = False,
    verify_local: bool = False,
) -> None:
    """Use the locked shared target and a verified same-recipe draft or source conversion."""
    recipe_data = prepared.parents[1]
    donor = prepared_root(recipe_data, donor_key)
    if prepared.name == "base" or donor == prepared:
        raise ValueError("Local preparation needs a versioned candidate and a different donor")
    target = lock["target"]
    prepare_target(root, prepared, target, verify=verify_local)
    if not use_draft or conversion_is_prepared(prepared, lock, build):
        return
    source = conversion_path(donor, lock)
    receipt_path = artifact_path(source, "prepared.json")
    previous = exl3_layout.read_object(receipt_path) if receipt_path.is_file() else {}
    if not conversion_matches(previous, lock):
        print(f"{recipe_data.name}: rebuilding draft (no compatible conversion)", flush=True)
        quantize(root, prepared, lock, build)
        return
    records = checked_records(source, previous, verify=verify_local)
    output = conversion_path(prepared, lock)
    with staged_preparation(output, {"image": build, "models": lock}) as stage:
        files = stage_files(source, stage, records, allow_copy=allow_copy)
        write_json(
            stage / "prepared.json",
            {
                **previous,
                "build": build,
                "producer": previous.get("producer", previous["build"]),
                "inventory": files,
            },
        )
    print(f"{recipe_data.name}: reused converted draft from {source}", flush=True)


@contextmanager
def preparation_lock(models: Path) -> Iterator[None]:
    """Hold the preparation lock; refuse to start when another process holds it."""
    guard = artifact_path(models, ".prepare.lock").open("a")
    try:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit(
                f"Another preparation is already running in {models}; wait for it to finish"
            ) from exc
        yield
    finally:
        guard.close()


def model_root(recipe: Path, models: Path) -> Path:
    """Resolve the recipe's data folder under the models mount: recipes/<recipe>."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,159}", recipe.name):
        raise ValueError("recipe folder name must match the recipe identifier")
    return models / "recipes" / recipe.name


def _read_approved_model_lock(recipe: Path, expected_sha256: str | None) -> dict[str, Any]:
    path = artifact_path(recipe, "config/models.lock.json")
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != expected_sha256:
        raise ValueError(f"EXL3 model lock changed after approval: {path}")
    lock = json.loads(contents)
    if not isinstance(lock, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return lock


def _prepare_on_host(args: argparse.Namespace, recipe: Path, pins: Path) -> int:
    sys.path.insert(0, str(RUNTIME.parents[1] / "scripts"))
    from launcher import gpu_groups
    from paths import data_home
    from preparation_commands import PreparationTarget, exl3_command
    from preparation_jobs import snapshot_source_input
    from writer_intents import run_direct_writer

    models = (args.models or data_home()).expanduser().resolve()
    selected_image = exl3_layout.read_object(RUNTIME / pins / "runtime.json")["image"]
    image = os.environ.get("LLM_RECIPES_RUNTIME_IMAGE") or selected_image
    needs_gpu = args.action == "quantize-draft" or (
        args.action == "upgrade-local" and not args.no_draft
    )
    target = PreparationTarget(
        recipe, RUNTIME, models, RUNTIME.parents[1] / "scripts", image, args.runtime_pin
    )
    lock_sha256 = None
    if args.action == "download":
        lock_sha256 = snapshot_source_input(recipe / "config/models.lock.json").sha256

    def command(operation: str) -> list[str]:
        recipe_data = model_root(recipe, models).relative_to(models)
        create_writable_paths(
            models,
            recipe_data,
            write_sources=args.action == "download" and bool(args.approved_files),
        )
        return exl3_command(
            target,
            args.action,
            uid=os.getuid(),
            gid=os.getgid(),
            groups=gpu_groups() if needs_gpu else [],
            use_draft=not args.no_draft,
            donor=args.donor,
            allow_copy=args.allow_copy,
            verify=args.verify,
            operation_id=operation,
            noninteractive=args.non_interactive,
            approved_files=None if args.approved_files is None else tuple(args.approved_files),
            model_lock_sha256=lock_sha256,
        )

    return run_direct_writer(models, recipe.name, command)


def cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, required=True)
    parser.add_argument("--runtime-pin", help=argparse.SUPPRESS)
    parser.add_argument("action", choices=("download", "quantize-draft", "upgrade-local"))
    parser.add_argument("--models", type=Path)
    parser.add_argument("--host", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--non-interactive", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--donor", default="base")
    parser.add_argument("--allow-copy", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--no-draft", action="store_true")
    parser.add_argument(
        "--approved-files",
        nargs="*",
        help="Required for download: approved bundle-id/filename paths; leave empty to verify only",
    )
    parser.add_argument("--model-lock-sha256", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.non_interactive and (not args.host or args.action != "upgrade-local"):
        parser.error("--non-interactive requires host upgrade-local")
    if args.no_draft and args.action == "quantize-draft":
        parser.error("--no-draft cannot be used with quantize-draft")
    recipe = args.recipe.resolve()
    try:
        pins = exl3_layout.selection(recipe, args.runtime_pin)
        if args.action == "download" and args.approved_files is None:
            parser.error("download requires --approved-files; use Prepare to preview missing files")
        if args.action != "download" and (
            args.approved_files is not None or args.model_lock_sha256
        ):
            parser.error("--approved-files and --model-lock-sha256 require download")
        if args.host and args.model_lock_sha256 is not None:
            parser.error("--model-lock-sha256 is supplied by the host")
        if args.action == "download" and not args.host and args.model_lock_sha256 is None:
            parser.error("download requires an approved model-lock checksum")
        if args.host:
            parser.exit(_prepare_on_host(args, recipe, pins))
        args.models = (args.models or Path("/models")).resolve()
        recipe_data = model_root(recipe, args.models)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    try:
        image_lock = exl3_layout.read_object(Path("/opt/build/versions.lock.json"))
        recipe_lock = exl3_layout.read_object(RUNTIME / pins / "container/versions.lock.json")
        if image_lock != recipe_lock:
            raise ValueError("Image build pins differ from the selected runtime")
        lock = (
            _read_approved_model_lock(recipe, args.model_lock_sha256)
            if args.action == "download"
            else exl3_layout.read_object(recipe / "config/models.lock.json")
        )
        prepared = prepared_root(recipe_data, pins.name or "base")
        create_managed_directory(prepared.parent)
        with preparation_lock(prepared.parent):
            if args.action == "download":
                prepare_downloads(
                    args.models,
                    prepared,
                    lock,
                    image_lock,
                    use_draft=not args.no_draft,
                    approved=tuple(args.approved_files or ()),
                )
            elif args.action == "quantize-draft":
                quantize(args.models, prepared, lock, image_lock)
            else:
                prepare_local(
                    args.models,
                    prepared,
                    args.donor,
                    lock,
                    image_lock,
                    use_draft=not args.no_draft,
                    allow_copy=args.allow_copy,
                    verify_local=args.verify,
                )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"{recipe.name}: {error}\n")


if __name__ == "__main__":
    cli()
