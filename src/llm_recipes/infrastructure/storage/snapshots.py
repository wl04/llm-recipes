"""Resolve canonical Hugging Face cache entries without adopting the cache."""

import os
import re
import stat
from pathlib import Path

from llm_recipes.application.models.importing import Stamp
from llm_recipes.domain.contracts import Problem, Reason


def snapshot_root(entry: Path) -> Path | None:
    return next(
        (
            parent
            for parent in entry.parents
            if parent.parent.name == "snapshots" and re.fullmatch(r"[0-9a-f]{40}", parent.name)
        ),
        None,
    )


def _link_stamp(info: os.stat_result) -> Stamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def snapshot_source(entry: Path) -> tuple[Path, Stamp | None]:
    """Return a canonical file path and bind a snapshot link to its own identity."""
    if not entry.is_absolute() or entry.parent.resolve(strict=True) != entry.parent:
        raise Problem(Reason.INVALID, "Select a canonical local model path")
    before = entry.lstat()
    if not stat.S_ISLNK(before.st_mode):
        return entry, None
    root = snapshot_root(entry)
    if root is None:
        raise Problem(Reason.INVALID, "Only pinned snapshot links are supported")
    raw = os.readlink(entry)
    blob = root.parent.parent / "blobs" / Path(raw).name
    if (
        not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", blob.name)
        or raw != os.path.relpath(blob, entry.parent)
        or blob.resolve(strict=True) != blob
        or not stat.S_ISREG(blob.lstat().st_mode)
    ):
        raise Problem(Reason.INVALID, "Snapshot link does not target a blob in its own cache")
    if entry.resolve(strict=True) != blob or _link_stamp(entry.lstat()) != _link_stamp(before):
        raise Problem(Reason.CHANGED, "Snapshot link changed during inspection")
    return blob, _link_stamp(before)
