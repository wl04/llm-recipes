"""Describe file views before admission and resolve output slots only at dispatch."""

from pathlib import Path
from typing import TYPE_CHECKING

from llm_recipes.application.models import ModelFile
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.preparation import MountPlan

from .policy import SCRATCH, WRITABLE, Mount

if TYPE_CHECKING:
    from llm_recipes.infrastructure.preparation import Selected

_SCRATCH = MountPlan(f"tmpfs:{SCRATCH}", "/tmp", "read-write")


def _bind(source: Path, target: str, slot: str = "") -> MountPlan:
    mode = "read-write" if target in WRITABLE else "read-only"
    return MountPlan(str(source), target, mode, slot)


def _model(file: ModelFile | PinnedFile, data: Path) -> MountPlan:
    source = data / "blobs" / file.sha256 if isinstance(file, PinnedFile) else Path(file.path)
    return _bind(source, "/model/" + Path(file.name).name)


def conversion_view(
    files: tuple[ModelFile | PinnedFile, ...], bundle: Path, data: Path, slot: str
) -> tuple[MountPlan, ...]:
    return (
        *(_model(file, data) for file in files),
        _bind(bundle, "/runtime"),
        _bind(data / "conversions" / "{intent}", "/output", slot),
        _SCRATCH,
    )


def serving_view(selected: Selected, data: Path) -> tuple[MountPlan, ...]:
    mounts = [_model(file, data) for file in selected.inputs.variant.files]
    for role, slot in selected.conversions:
        name = "projector.gguf" if role == "projector" else role
        target = "/draft" if role == "draft" else "/model/" + name
        mounts.append(_bind(data / "conversions" / "{intent}" / name, target, slot))
    if selected.draft and "draft" not in dict(selected.conversions):
        mounts.extend(_bind(Path(f.path), "/draft/" + f.name) for f in selected.draft.files)
    return (*mounts, _bind(selected.inputs.bundle.source, "/runtime"), _SCRATCH)


def capture(view: tuple[MountPlan, ...], roots: dict[str, Path]) -> tuple[Mount, ...]:
    """Resolve only the declared slot segment, never placeholders in user paths."""
    mounts = []
    for item in view:
        if item == _SCRATCH:
            continue  # Launch supplies the private tmpfs for every file view.
        source = Path(item.source)
        if item.slot:
            root = roots[item.slot]
            suffix = source.relative_to(root.parent / "{intent}")
            if ".." in suffix.parts:
                raise Problem(Reason.CHANGED, "Invalid conversion output path")
            source = root / suffix
        mounts.append(Mount.capture(source, item.target))
    return tuple(mounts)
