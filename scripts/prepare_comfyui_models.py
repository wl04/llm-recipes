#!/usr/bin/env python3
"""Download and verify the models for a bundled ComfyUI workflow."""

import argparse
import fcntl
import json
import os
import re
import sys
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

import paths
from launcher import instance_name
from lifecycle_locks import data_guard
from model_artifacts import artifact_path, reuse_download, sha256
from preparation_recovery import require_no_interrupted_jobs

RECIPE = Path(__file__).resolve().parents[1] / "recipes/comfyui"
LOCKS = RECIPE / "config/workflows"


@dataclass(frozen=True)
class Checkpoint:
    repository: str
    revision: str
    filename: str
    size_bytes: int
    sha256: str

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"

    @property
    def relative_path(self) -> str:
        """Location beneath the recipe data root, independent of the filesystem."""
        relative = self.filename if "/" in self.filename else f"checkpoints/{self.filename}"
        return f"models/{relative}"

    def path(self, recipe_root: Path) -> Path:
        return artifact_path(recipe_root, self.relative_path)


def parse_checkpoint(lock: object, path: Path, *, workflow: bool = False) -> Checkpoint:
    if not isinstance(lock, dict):
        raise ValueError(f"Expected a model object in {path}")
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
    return Checkpoint(**lock)


def load_workflow(path: Path) -> list[Checkpoint]:
    try:
        entries = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid workflow lock {path}: {error}") from error
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Expected a nonempty model list in {path}")
    return [parse_checkpoint(entry, path, workflow=True) for entry in entries]


def verify_checkpoint(checkpoint: Checkpoint, path: Path) -> None:
    if path.stat().st_size != checkpoint.size_bytes or sha256(path) != checkpoint.sha256:
        raise ValueError(f"Checkpoint size or checksum differs from the lock: {path}")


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


def prepare_checkpoint(checkpoint: Checkpoint, path: Path, data_root: Path | None = None) -> None:
    """Resume a partial file and publish verified bytes without replacing existing models."""
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if path.exists():
            verify_checkpoint(checkpoint, path)
            return
        stage = artifact_path(path.parent, f".{path.name}.{checkpoint.sha256}.part")
        offset = stage.stat().st_size if stage.exists() else 0
        if offset < checkpoint.size_bytes:
            if data_root is not None and reuse_download(
                data_root, path, checkpoint.size_bytes, checkpoint.sha256
            ):
                stage.unlink(missing_ok=True)
                return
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
        root = paths.recipe_data_dir(models, instance_name(recipe.name))
        if args.smoke:
            lock = recipe / "config/models.lock.json"
            pins = [parse_checkpoint(json.loads(lock.read_text()), lock)]
        else:
            pins = load_workflow(locks / f"{args.workflow}.lock.json")
        inherited = args.data_guard_fd
        with data_guard(models, exclusive=inherited is not None, inherited=inherited):
            if inherited is None:
                require_no_interrupted_jobs(paths.runtime_prefix().expanduser().resolve(), models)
            for index, pin in enumerate(pins, 1):
                target = pin.path(root)
                action = "Verifying" if target.exists() else "Preparing"
                print(
                    f"[{index}/{len(pins)}] {action} {target} ({pin.size_bytes:,} bytes)",
                    flush=True,
                )
                prepare_checkpoint(pin, target, models)
    except (OSError, HTTPException, ValueError, TypeError) as error:
        print(f"Model preparation failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified {len(pins)} model file(s) for {selection}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
