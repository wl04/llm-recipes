"""Rank projected selections without changing a draft or inferring hardware defaults."""

from collections.abc import Sequence
from dataclasses import dataclass

from llm_recipes.domain.capacity import Estimate, Fit
from llm_recipes.domain.compatibility import Compatibility, Outcome
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Scalar,
    canonical,
    validate_options,
)
from llm_recipes.domain.settings import Descriptor, resolve


@dataclass(frozen=True, slots=True, order=True)
class Target:
    model: str
    runtime: str
    devices: tuple[str, ...]
    hardware: str = ""

    def __post_init__(self) -> None:
        if not self.model or not self.runtime or not self.devices or not all(self.devices):
            raise Problem(Reason.INVALID, "Missing recommendation identity")


@dataclass(frozen=True, slots=True)
class Preset:
    name: str
    target: Target
    values: Options
    source: str

    def __post_init__(self) -> None:
        validate_options(self.values)
        if not self.name or not self.source or not self.values:
            raise Problem(Reason.INVALID, "Incomplete preset")


def _supported(target: Target, selected: Preset, supported: tuple[Preset, ...]) -> bool:
    # Tuple equality alone equates booleans with integers and integers with floats.
    return selected.target == target and any(
        item == selected and canonical(item.values) == canonical(selected.values)
        for item in supported
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """The adapter projects compatibility and capacity for this exact selection."""

    target: Target
    compatibility: Compatibility
    estimate: Estimate
    tradeoff: str
    preset: Preset | None = None


@dataclass(frozen=True, slots=True)
class Exclusion:
    candidate: Candidate
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Ranking:
    eligible: tuple[Candidate, ...]
    excluded: tuple[Exclusion, ...]


def rank(candidates: tuple[Candidate, ...], supported: tuple[Preset, ...] = ()) -> Ranking:
    """Prefer direct support, then lower peak staging cost, then stable identities."""
    eligible: list[Candidate] = []
    excluded: list[Exclusion] = []
    for candidate in candidates:
        compatibility = candidate.compatibility
        estimate = candidate.estimate
        reasons = compatibility.blockers + estimate.blockers + estimate.warnings
        if compatibility.outcome not in {Outcome.COMPATIBLE, Outcome.PREPARATION_REQUIRED}:
            reasons += ("Compatibility not established",)
        if estimate.fit is not Fit.FITS or estimate.peak_disk is None:
            reasons += ("Capacity fit not established",)
        if candidate.preset and not _supported(candidate.target, candidate.preset, supported):
            reasons += ("Preset not supported for this selection",)
        if reasons:
            excluded.append(Exclusion(candidate, reasons))
        else:
            eligible.append(candidate)
    eligible.sort(
        key=lambda item: (
            item.compatibility.outcome is Outcome.PREPARATION_REQUIRED,
            item.estimate.peak_disk,
            item.target,
            item.preset.name if item.preset else "",
        )
    )
    return Ranking(tuple(eligible), tuple(excluded))


@dataclass(frozen=True, slots=True)
class Override:
    key: str
    suggested: Scalar
    value: Scalar


@dataclass(frozen=True, slots=True)
class Configuration:
    effective: Options
    sources: tuple[tuple[str, str], ...]
    differences: tuple[Override, ...]


def configure(
    descriptors: Sequence[Descriptor],
    overrides: Options,
    target: Target,
    *,
    supported: tuple[Preset, ...] = (),
    selected: Preset | None = None,
) -> Configuration:
    """Resolve one explicit choice. Persist effective values, not a preset reference."""
    validate_options(overrides)
    sources = {field.key: target.runtime for field in descriptors}
    if selected is not None:
        if not _supported(target, selected, supported):
            raise Problem(Reason.UNSUPPORTED, "Preset not supported for this selection")
        sources.update((key, selected.source) for key, _ in selected.values)
    suggested = dict(resolve(descriptors, selected.values if selected else ()))
    effective = resolve(descriptors, tuple((suggested | dict(overrides)).items()))
    sources.update((key, "user") for key, _ in overrides)
    differences = tuple(
        Override(key, suggested[key], value) for key, value in effective if suggested[key] != value
    )
    return Configuration(effective, tuple(sorted(sources.items())), differences)
