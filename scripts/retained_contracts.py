"""Collect independent payload claims for retained recipe layouts."""

import stat
from collections.abc import Iterable, Iterator
from pathlib import Path

from doctor import read_json
from model_artifacts import FileClaim
from prepare_comfyui_models import Checkpoint, load_workflow, parse_checkpoint


def comfyui_claims(recipe_directories: Iterable[Path]) -> dict[str, FileClaim]:
    """Collect smoke and workflow pins from selections sharing a recipe data root.

    The caller supplies all applicable, independently identified selections and
    must keep their inputs stable. No claims are inferred from model bytes.
    """
    claims: dict[str, FileClaim] = {}
    for recipe in recipe_directories:
        for checkpoint in _checkpoints(recipe):
            name = checkpoint.relative_path
            claim: FileClaim = {"size": checkpoint.size_bytes, "sha256": checkpoint.sha256}
            if claims.setdefault(name, claim) != claim:
                raise ValueError(f"Conflicting retained claims for {name}: {recipe}")
    return claims


def _checkpoints(recipe: Path) -> Iterator[Checkpoint]:
    config = recipe / "config"
    smoke = config / "models.lock.json"
    _require_lock(smoke)
    yield parse_checkpoint(read_json(smoke), smoke)
    workflows = config / "workflows"
    try:
        info = workflows.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Not a real ComfyUI workflow directory: {workflows}")
    for lock in sorted(workflows.iterdir()):
        if lock.name.endswith(".lock.json"):
            _require_lock(lock)
            yield from load_workflow(lock)


def _require_canonical(path: Path) -> None:
    if not path.is_absolute() or path != path.resolve():
        raise ValueError(f"Redirected ComfyUI lock: {path}")


def _require_lock(path: Path) -> None:
    _require_canonical(path)
    try:
        info = path.lstat()
    except OSError as error:
        raise ValueError(f"Cannot inspect ComfyUI lock: {path}: {error}") from error
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular ComfyUI lock: {path}")
