"""Observe installed releases and effective runtime pins without inspecting Docker."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pinned_runtime_jobs as pinned
from build_runtime import ResolvedRuntime, resolve_runtime
from launcher import Recipe


@dataclass(frozen=True)
class RuntimeInventoryEntry:
    runtime: ResolvedRuntime
    selections: tuple[tuple[str, str], ...]
    installed: bool = False
    job: pinned.PinnedJob | None = None

    @property
    def variant(self) -> str:
        return "default" if self.runtime.family == self.runtime.locator else self.runtime.pins.name


@dataclass(frozen=True)
class RuntimeInventory:
    entries: tuple[RuntimeInventoryEntry, ...]
    warnings: tuple[str, ...]


def observe_runtime_inventory(
    snapshot: Path, members: Iterable[Recipe], *, prefix: Path | None = None
) -> RuntimeInventory:
    """Read descriptors independently; library membership only annotates and orders rows."""
    root = snapshot / "runtimes"
    runtimes: dict[Path, ResolvedRuntime] = {}
    selections: dict[Path, list[tuple[str, str]]] = {}
    warnings: list[str] = []
    descriptors = sorted((*root.glob("*/runtime.json"), *root.glob("*/releases/*/runtime.json")))
    for descriptor in descriptors:
        locator = descriptor.parent.relative_to(root).as_posix()
        try:
            runtime = resolve_runtime(snapshot, locator)
        except (OSError, ValueError, RuntimeError) as error:
            warnings.append(f"{locator}: {error}")
        else:
            runtimes[runtime.pins] = runtime
    installed = set(runtimes)
    for recipe in members:
        try:
            runtime = runtimes.get(recipe.runtime_directory) or ResolvedRuntime.from_recipe(recipe)
        except (IndexError, OSError, ValueError, RuntimeError) as error:
            warnings.append(f"{recipe.name}: {error}")
        else:
            runtimes[runtime.pins] = runtime
            selections.setdefault(runtime.pins, []).append((recipe.name, recipe.image))
    active: dict[tuple[str, str], pinned.PinnedJob] = {}
    if prefix is not None and snapshot == prefix / "app":
        try:
            history = pinned.list_pinned_jobs(
                prefix, on_unreadable=lambda: warnings.append("Unreadable pinned job record.")
            )
        except (OSError, ValueError, RuntimeError) as error:
            warnings.append(f"Pinned jobs: {error}")
        else:
            for job in history:
                if job.unresolved:
                    active.setdefault((job.locator, job.tag), job)
    entries = tuple(
        RuntimeInventoryEntry(
            runtime,
            tuple(sorted(selections.get(runtime.pins, ()))),
            runtime.pins in installed,
            active.get((runtime.locator, runtime.image)) if runtime.pins in installed else None,
        )
        for runtime in sorted(
            runtimes.values(),
            key=lambda item: (
                item.pins not in selections,
                item.family,
                item.locator == item.family,
                item.locator,
                item.pins,
            ),
        )
    )
    return RuntimeInventory(entries, tuple(warnings))
