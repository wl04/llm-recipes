#!/usr/bin/env python3
"""Download and verify the models for a bundled ComfyUI workflow."""

import argparse
import fcntl
import json
import os
import re
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

import paths
from lifecycle_locks import data_guard
from model_artifacts import artifact_path, file_info, sha256, source_bundle

RECIPE = Path(__file__).resolve().parents[1] / "recipes/comfyui"
LOCKS = RECIPE / "config/workflows"


@dataclass(frozen=True)
class Checkpoint:
    repository: str
    revision: str
    filename: str
    size_bytes: int
    sha256: str
    model_id: str | None

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"

    @property
    def comfyui_name(self) -> str:
        return self.filename if "/" in self.filename else f"checkpoints/{self.filename}"

    def path(self, data_root: Path) -> Path:
        return artifact_path(source_bundle(data_root, self.model_id), self.filename)


def parse_checkpoint(
    lock: object, path: Path, *, workflow: bool = False, retained_claim: bool = False
) -> Checkpoint:
    if not isinstance(lock, dict):
        raise ValueError(f"Expected a model object in {path}")
    # Historical recipe-local claims can predate the shared bundle ID.
    if not retained_claim or "model_id" in lock:
        source_bundle(Path(), lock.get("model_id"))
    filename = r"[\w.-]+\.safetensors"
    if workflow:
        filename = rf"(?:[\w-]+/)?{filename}"
    for key, pattern in (
        ("repository", r"[\w-][\w.-]*/[\w-][\w.-]*"),
        ("revision", r"[0-9a-f]{40}"),
        ("filename", filename),
        ("sha256", r"[0-9a-f]{64}"),
    ):
        if not isinstance(lock.get(key), str) or not re.fullmatch(pattern, lock[key], re.ASCII):
            raise ValueError(f"Invalid {key} in {path}")
    if type(lock.get("size_bytes")) is not int or lock["size_bytes"] <= 0:
        raise ValueError(f"Invalid size_bytes in {path}")
    return Checkpoint(**{"model_id": None, **lock})


def load_smoke_checkpoint(recipe: Path) -> Checkpoint:
    lock = recipe / "config/models.lock.json"
    return parse_checkpoint(json.loads(lock.read_text()), lock)


def load_workflow(path: Path, *, retained_claim: bool = False) -> list[Checkpoint]:
    try:
        entries = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid workflow lock {path}: {error}") from error
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Expected a nonempty model list in {path}")
    checkpoints = [
        parse_checkpoint(entry, path, workflow=True, retained_claim=retained_claim)
        for entry in entries
    ]
    return checkpoints if retained_claim else list(_model_projection(checkpoints).values())


def _model_projection(checkpoints: Iterable[Checkpoint]) -> dict[str, Checkpoint]:
    projection: dict[str, Checkpoint] = {}
    for checkpoint in checkpoints:
        if projection.setdefault(checkpoint.comfyui_name, checkpoint) != checkpoint:
            raise ValueError(f"Conflicting ComfyUI model pins for {checkpoint.comfyui_name}")
    return projection


def serving_checkpoints(recipe: Path, *, smoke_only: bool) -> dict[str, Checkpoint]:
    checkpoints = [load_smoke_checkpoint(recipe)]
    if not smoke_only:
        for lock in sorted((recipe / "config/workflows").glob("*.lock.json")):
            checkpoints.extend(load_workflow(lock))
    return _model_projection(checkpoints)


def verify_checkpoint(checkpoint: Checkpoint, path: Path, *, checksum: bool = True) -> None:
    if file_info(path).st_size != checkpoint.size_bytes:
        raise ValueError(f"Checkpoint size differs from the lock: {path}")
    if checksum and sha256(path) != checkpoint.sha256:
        raise ValueError(f"Checkpoint checksum differs from the lock: {path}")


def download_remaining(checkpoint: Checkpoint, stage: Path, offset: int) -> None:
    request = Request(checkpoint.url)
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    with urlopen(request, timeout=60) as response:
        if response.status == 206:
            expected = f"bytes {offset}-{checkpoint.size_bytes - 1}/{checkpoint.size_bytes}"
            if response.headers.get("Content-Range") != expected:
                raise ValueError(f"Unexpected Content-Range for {checkpoint.filename}")
        elif response.status == 200:
            offset = 0  # The server may ignore Range and send the whole file.
        else:
            raise ValueError(f"Unexpected HTTP {response.status} for {checkpoint.filename}")
        with stage.open("ab" if offset else "wb") as output:
            while chunk := response.read(1024 * 1024):
                if output.tell() + len(chunk) > checkpoint.size_bytes:
                    raise ValueError(f"Download exceeds the locked size: {checkpoint.filename}")
                output.write(chunk)
            if output.tell() != checkpoint.size_bytes:
                raise ValueError(f"Incomplete download, rerun to resume: {checkpoint.filename}")


def prepare_checkpoint(checkpoint: Checkpoint, data_root: Path) -> None:
    """Resume a partial file and publish verified bytes without replacing existing models."""
    path = checkpoint.path(data_root)
    paths.create_managed_directory(path.parent)
    bundle = source_bundle(data_root, checkpoint.model_id)
    directory = os.open(bundle, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        path = checkpoint.path(data_root)
        if path.exists():
            verify_checkpoint(checkpoint, path)
            return
        stage = artifact_path(path.parent, f".{path.name}.{checkpoint.sha256}.part")
        try:
            info = stage.lstat()
        except FileNotFoundError:
            offset = 0
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Unsafe partial checkpoint: {stage}")
            offset = info.st_size
        if offset < checkpoint.size_bytes:
            download_remaining(checkpoint, stage, offset)
        try:
            verify_checkpoint(checkpoint, stage)
        except ValueError:
            stage.unlink()
            raise
        try:
            path.hardlink_to(stage)
        except FileExistsError:
            verify_checkpoint(checkpoint, path)
        stage.unlink()
    finally:
        os.close(directory)


def main(argv: list[str] | None = None) -> int:
    from preparation_recovery import require_no_interrupted_jobs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", help="Workflow lock name from the selected recipe")
    parser.add_argument("--smoke", action="store_true", help="Prepare only the smoke checkpoint")
    parser.add_argument("--recipe", type=Path, help="Explicit selected recipe directory")
    parser.add_argument("--models", type=Path, default=paths.data_home(), help="Host data root")
    parser.add_argument("--data-guard-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if (args.workflow is None) == (not args.smoke):
        parser.error("Select either a workflow or --smoke")
    recipe = args.recipe.expanduser().resolve() if args.recipe else RECIPE
    locks = recipe / "config/workflows" if args.recipe else LOCKS
    if args.workflow is not None:
        workflows = sorted(p.name.removesuffix(".lock.json") for p in locks.glob("*.lock.json"))
        if args.workflow not in workflows:
            parser.error(f"Unknown workflow {args.workflow!r}; choose from {', '.join(workflows)}")
    selection = "smoke" if args.smoke else args.workflow
    try:
        models = args.models.expanduser().resolve()
        if args.smoke:
            pins = [load_smoke_checkpoint(recipe)]
        else:
            pins = load_workflow(locks / f"{args.workflow}.lock.json")
        inherited = args.data_guard_fd
        with data_guard(models, exclusive=inherited is not None, inherited=inherited):
            if inherited is None:
                require_no_interrupted_jobs(paths.runtime_prefix().expanduser().resolve(), models)
            for index, pin in enumerate(pins, 1):
                target = pin.path(models)
                action = "Verifying" if target.exists() else "Preparing"
                print(
                    f"[{index}/{len(pins)}] {action} {target} ({pin.size_bytes:,} bytes)",
                    flush=True,
                )
                prepare_checkpoint(pin, models)
    except (OSError, HTTPException, ValueError, TypeError) as error:
        print(f"Model preparation failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified {len(pins)} model file(s) for {selection}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
