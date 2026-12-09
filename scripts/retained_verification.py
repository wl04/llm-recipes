"""Bind a removal plan's recipe transfers to independent retained authorities."""

import stat
from dataclasses import dataclass
from pathlib import Path

from launcher import discover_recipes
from model_artifacts import FileClaim
from removal_safety import RemovalPlan
from retained_artifacts import Transfer, pin_transfer_inventory, verify_transfer_inventory
from retained_contracts import recipe_transfer_claims
from retained_selections import RetainedSelections, capture_retained_selections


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
    pins: tuple[_PayloadPin, ...]

    def verify(self, payload: Path) -> None:
        """Verify staged or published bytes against the pinned consumer claims."""
        records = {pin.path: pin.claim() for pin in self.pins}
        verify_transfer_inventory(self.transfer, payload, self.models, records)


def bind_retained_transfers(plan: RemovalPlan, checkout: Path) -> tuple[RetainedTransferProof, ...]:
    """Preflight all recognized recipe links; this neither stages nor authorizes deletion.

    Callers must hold the lifecycle guards and check other retained authorities,
    including trials. An unrecognized recipient cannot be certified here.
    """
    if plan.blockers:
        raise ValueError("Removal plan is blocked: " + "; ".join(plan.blockers))
    return tuple(_bind_transfer(plan, checkout, transfer) for transfer in plan.transfers)


def _bind_transfer(plan: RemovalPlan, checkout: Path, transfer: Transfer) -> RetainedTransferProof:
    models, prefix = plan.inventory.models, plan.inventory.prefix
    recipe = _consumer_name(models, transfer.link)
    selections = capture_retained_selections(prefix, checkout, recipe)
    files = tuple(
        transfer.link / name for name, info in transfer.entries if stat.S_ISREG(info.mode)
    )
    variants = (
        discover_recipes(directory.parent, local=False, name=recipe)[recipe]
        for directory in selections.directories
    )
    sources = (
        claims
        for variant in variants
        for claims in recipe_transfer_claims(variant, models, transfer.link, files)
    )
    pinned = pin_transfer_inventory(transfer, models, sources)
    if capture_retained_selections(prefix, checkout, recipe) != selections:
        raise ValueError(f"Retained selections changed for {transfer.link}")
    pins = tuple(
        _PayloadPin(name, claim["sha256"], claim.get("size")) for name, claim in pinned.items()
    )
    return RetainedTransferProof(transfer, models, selections, pins)


def _consumer_name(models: Path, link: Path) -> str:
    root = models / "recipes"
    if link.is_relative_to(root):
        parts = link.relative_to(root).parts
        if len(parts) >= 2 and ".." not in parts:
            return parts[0]
    raise ValueError(f"Cannot establish retained transfer authority: {link}")
