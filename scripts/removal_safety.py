"""Read removal plans and revalidate their scope while managed writers are excluded."""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from docker_bindings import inspect_recorded_bindings
from docker_endpoint import DockerEngine
from launcher import comfyui_data_guard
from lifecycle_locks import baseline_guard, data_guard, file_guard, trial_guard
from local_artifacts import LocalArtifact, RemovalInventory, inventory_removal
from preparation_recovery import require_no_interrupted_jobs
from removal_journal import RemovalRecovery
from removal_mounts import require_safe_removal_mounts
from retained_artifacts import Transfer, plan_preservation

REMOVAL_CATEGORIES = ("models", "logs", "baselines", "backups", "jobs")


@dataclass(frozen=True)
class RemovalSpace:
    """Bytes a scope holds, bytes its deletion frees, and extra bytes staging may need."""

    logical_bytes: int
    reclaimable_bytes: int
    staging_bytes: int


@dataclass(frozen=True)
class RemovalPlan:
    inventory: RemovalInventory
    transfers: tuple[Transfer, ...]
    blockers: tuple[str, ...]
    categories: tuple[str, ...] | None = None
    excluded: tuple[LocalArtifact, ...] = ()
    space: RemovalSpace = RemovalSpace(0, 0, 0)


def plan_removal(
    prefix: Path, models: Path, recipe: str, *, categories: tuple[str, ...] | None = None
) -> RemovalPlan:
    """Collect ownership and dependent links without modifying either root."""
    inventory = inventory_removal(prefix, models, recipe)
    departing = tuple(item.path for item in inventory.artifacts)
    excluded: tuple[LocalArtifact, ...] = ()
    if categories is not None:
        if not categories or set(categories).difference(REMOVAL_CATEGORIES):
            raise ValueError("Select one or more recognized cleanup categories")
        categories = tuple(kind for kind in REMOVAL_CATEGORIES if kind in categories)
        inventory, excluded, departing = _select_categories(inventory, categories)
    preservation = [
        plan_preservation(inventory.models / folder, departing)
        for folder in ("recipes", "projectors", "comfyui-backups", "comfyui-trials")
    ]
    transfers = sorted(
        (transfer for plan in preservation for transfer in plan.transfers),
        key=lambda transfer: -transfer.hops,
    )
    blockers = (*inventory.blockers, *(reason for plan in preservation for reason in plan.blockers))
    return RemovalPlan(
        inventory,
        tuple(transfers),
        blockers,
        categories,
        excluded,
        _scope_space(departing, tuple(transfers)),
    )


def _select_categories(
    inventory: RemovalInventory, categories: tuple[str, ...]
) -> tuple[RemovalInventory, tuple[LocalArtifact, ...], tuple[Path, ...]]:
    selected = tuple(item for item in inventory.artifacts if item.kind in categories)
    excluded = tuple(item for item in inventory.artifacts if item.kind not in categories)
    overlaps: list[str] = []
    departing: list[Path] = []
    for item in selected:
        conflicting = [
            other
            for other in excluded
            if item.path.is_relative_to(other.path) or other.path.is_relative_to(item.path)
        ]
        if not conflicting:
            departing.append(item.path)
        overlaps.extend(
            f"Selected {item.kind} path overlaps retained {other.kind} path: "
            f"{item.path} and {other.path}"
            for other in conflicting
        )
    return (
        replace(
            inventory,
            artifacts=selected,
            blockers=(*inventory.blockers, *overlaps),
            user_data=inventory.user_data if "models" in categories else (),
        ),
        excluded,
        tuple(departing),
    )


Measured = dict[tuple[int, int], tuple[int, int]]


def _scope_space(paths: tuple[Path, ...], transfers: tuple[Transfer, ...]) -> RemovalSpace:
    """Estimate a scope read-only; only bytes no other link or transfer keeps can be reclaimed."""
    measured: Measured = {}
    for path in paths:
        try:
            _measure(path, measured)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ValueError(f"Cannot measure the size of {path}: {error}") from error
    shared = {
        (identity.device, identity.inode)
        for transfer in transfers
        if transfer.share_payloads
        for _, identity in transfer.entries
        if stat.S_ISREG(identity.mode)
    }
    return RemovalSpace(
        sum(size for size, _ in measured.values()),
        sum(size for key, (size, links) in measured.items() if links == 1 and key not in shared),
        sum(transfer.logical_bytes for transfer in transfers if not transfer.share_payloads),
    )


def _measure(root: Path, measured: Measured) -> None:
    """Record every regular-file byte under one path, counting each inode once and no symlink."""
    pending = [root]
    while pending:
        current = pending.pop()
        observed = current.lstat()
        if stat.S_ISLNK(observed.st_mode):
            continue
        if stat.S_ISDIR(observed.st_mode):
            pending.extend(Path(entry.path) for entry in os.scandir(current))
            continue
        measured[(observed.st_dev, observed.st_ino)] = (observed.st_size, observed.st_nlink)


def tolerate_in_flight(plan: RemovalPlan, recovery: RemovalRecovery) -> RemovalPlan:
    """Drop blockers for paths this published journal already committed to removing."""
    blocking = tuple(blocker for blocker in plan.blockers if not recovery.explains(blocker))
    return plan if blocking == plan.blockers else replace(plan, blockers=blocking)


@contextmanager
def guard_removal_scope(
    plan: RemovalPlan,
    *,
    engine: DockerEngine | None = None,
    recovery: RemovalRecovery | None = None,
) -> Iterator[None]:
    """Exclude managed writers and check mounts without authorizing deletion."""
    prefix, models, recipe = plan.inventory.prefix, plan.inventory.models, plan.inventory.recipe
    if any(not root.is_absolute() or root != root.resolve() for root in (prefix, models)):
        raise ValueError("Removal roots changed since preview")
    if prefix.is_relative_to(models) or models.is_relative_to(prefix):
        raise ValueError("Removal requires separate runtime and model roots")
    if recovery is not None:
        plan = tolerate_in_flight(plan, recovery)
    if plan.blockers:
        raise ValueError("Removal plan is blocked: " + "; ".join(plan.blockers))

    def replanned() -> RemovalPlan:
        current = plan_removal(prefix, models, recipe, categories=plan.categories)
        return tolerate_in_flight(current, recovery) if recovery is not None else current

    paths = {item.path for item in plan.inventory.artifacts}
    paths.update(item.ownership for item in plan.inventory.artifacts if item.ownership is not None)
    paths.update(transfer.link.parent for transfer in plan.transfers)
    scopes = tuple(sorted(paths))
    require_safe_removal_mounts(prefix, models, scopes)
    with (
        trial_guard(prefix, exclusive=True) as trial,
        file_guard(prefix / ".install.lock", exclusive=True) as installation,
        comfyui_data_guard(models, exclusive=True) as comfyui,
        data_guard(models, exclusive=True) as data,
        baseline_guard(prefix, exclusive=True) as baseline,
        file_guard(prefix / "locks/output-ownership.lock", exclusive=True) as ownership,
    ):
        require_no_interrupted_jobs(
            prefix, models, except_removal=recovery.operation if recovery else None
        )
        if replanned() != plan:
            raise ValueError("Removal scope changed; review a new plan")
        if scopes:
            try:
                current = engine if engine is not None else DockerEngine.current(interactive=False)
            except subprocess.CalledProcessError as error:
                detail = (error.stderr or "").strip() or "Cannot select the Docker daemon"
                raise ValueError(detail) from error
            bindings = inspect_recorded_bindings(scopes, prefix=prefix, current=current)
            if bindings:
                binding = bindings[0]
                raise ValueError(
                    f"A container still mounts removal scope: {binding.container}"
                    f" ({binding.source})"
                )
        require_safe_removal_mounts(prefix, models, scopes)
        if replanned() != plan:
            raise ValueError("Removal scope changed; review a new plan")
        _verify_removal_locks(
            (
                (prefix / "locks/trial-writers.lock", trial),
                (prefix / ".install.lock", installation),
                (models / ".comfyui-data.lock", comfyui),
                (models / ".lifecycle.lock", data),
                (prefix / "locks/baseline-writers.lock", baseline),
                (prefix / "locks/output-ownership.lock", ownership),
            )
        )
        yield


def _verify_removal_locks(locks: tuple[tuple[Path, int], ...]) -> None:
    for path, descriptor in locks:
        try:
            unchanged = path.parent.resolve() == path.parent and os.path.samestat(
                path.lstat(), os.fstat(descriptor)
            )
        except OSError as error:
            raise ValueError(f"Removal lock changed: {path}") from error
        if not unchanged:
            raise ValueError(f"Removal lock changed: {path}")
