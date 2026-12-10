"""Bind a removal plan's recipe transfers to independent retained authorities."""

import stat
from dataclasses import dataclass
from pathlib import Path

from launcher import discover_recipes, require_selected_root
from model_artifacts import FileClaim
from removal_safety import RemovalPlan
from retained_artifacts import Transfer, pin_transfer_inventory, verify_transfer_inventory
from retained_contracts import recipe_transfer_claims
from retained_selections import (
    RetainedSelections,
    RetainedTrial,
    capture_retained_selections,
    capture_retained_trials,
)


@dataclass(frozen=True)
class _PayloadPin:
    path: str
    sha256: str
    size: int | None

    def claim(self) -> FileClaim:
        if self.size is None:
            return {"sha256": self.sha256}
        return {"sha256": self.sha256, "size": self.size}


@dataclass(frozen=True)
class RetainedTransferProof:
    transfer: Transfer
    models: Path
    selections: RetainedSelections
    trials: tuple[RetainedTrial, ...]
    pins: tuple[_PayloadPin, ...]

    def verify(self, payload: Path) -> None:
        """Verify staged or published bytes against the pinned consumer claims."""
        records = {pin.path: pin.claim() for pin in self.pins}
        verify_transfer_inventory(self.transfer, payload, self.models, records)


def bind_retained_transfers(
    plan: RemovalPlan, checkout: Path, *, trial_registries: tuple[Path, ...]
) -> tuple[RetainedTransferProof, ...]:
    """Preflight recognized recipe links; this neither stages nor authorizes deletion.

    Callers must hold lifecycle guards and supply every applicable trial registry.
    Unrecognized recipients cannot be certified here.
    """
    if plan.blockers:
        raise ValueError("Removal plan is blocked: " + "; ".join(plan.blockers))
    models = plan.inventory.models
    trials = _trials(trial_registries, models)
    _require_departing_unclaimed_by_trials(plan, trials)
    proofs = tuple(_bind_transfer(plan, checkout, transfer, trials) for transfer in plan.transfers)
    if _trials(trial_registries, models) != trials:
        raise ValueError("Retained trial inputs changed during removal planning")
    return proofs


def _bind_transfer(
    plan: RemovalPlan, checkout: Path, transfer: Transfer, trials: tuple[RetainedTrial, ...]
) -> RetainedTransferProof:
    models, prefix = plan.inventory.models, plan.inventory.prefix
    recipe = _consumer_name(models, transfer.link)
    applicable_trials = tuple(trial for trial in trials if recipe in trial.recipes)
    allow_trial_only = bool(applicable_trials)
    selections = capture_retained_selections(
        prefix, checkout, recipe, allow_no_definition=allow_trial_only
    )
    files = tuple(
        transfer.link / name for name, info in transfer.entries if stat.S_ISREG(info.mode)
    )
    directories = dict.fromkeys(
        (
            *selections.directories,
            *(trial.checkout / "recipes" / recipe for trial in applicable_trials),
        )
    )
    variants = (
        *selections.selected,
        *(
            discover_recipes(directory.parent, local=False, name=recipe)[recipe]
            for directory in directories
        ),
    )
    for variant in variants:
        require_selected_root(variant, models)
    sources = (
        claims
        for variant in variants
        for claims in recipe_transfer_claims(variant, models, transfer.link, files)
    )
    pinned = pin_transfer_inventory(transfer, models, sources)
    current = capture_retained_selections(
        prefix, checkout, recipe, allow_no_definition=allow_trial_only
    )
    if current != selections:
        raise ValueError(f"Retained selections changed for {transfer.link}")
    pins = tuple(
        _PayloadPin(name, claim["sha256"], claim.get("size")) for name, claim in pinned.items()
    )
    return RetainedTransferProof(transfer, models, selections, applicable_trials, pins)


def _trials(registries: tuple[Path, ...], models: Path) -> tuple[RetainedTrial, ...]:
    return tuple(
        trial
        for directory in dict.fromkeys(registries)
        for trial in capture_retained_trials(directory, models)
    )


def _require_departing_unclaimed_by_trials(
    plan: RemovalPlan, trials: tuple[RetainedTrial, ...]
) -> None:
    recipes = plan.inventory.models / "recipes"
    for trial in trials:
        for name in trial.recipes:
            root = recipes / name
            for artifact in plan.inventory.artifacts:
                path = artifact.path
                if path.is_relative_to(root) or root.is_relative_to(path):
                    raise ValueError(
                        f"Retained trial {trial.runtime}/{trial.release} "
                        f"directly uses removal scope: {path}"
                    )


def _consumer_name(models: Path, link: Path) -> str:
    root = models / "recipes"
    if link.is_relative_to(root):
        parts = link.relative_to(root).parts
        if len(parts) >= 2 and ".." not in parts:
            return parts[0]
    raise ValueError(f"Cannot establish retained transfer authority: {link}")
