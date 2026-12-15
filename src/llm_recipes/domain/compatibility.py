"""Combine release-specific evidence independently of readiness or verification."""

from dataclasses import dataclass
from enum import StrEnum

from llm_recipes.domain.contracts import Problem, Reason


class Outcome(StrEnum):
    COMPATIBLE = "compatible"
    PREPARATION_REQUIRED = "preparation_required"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Check:
    """Project each applicable constraint, including unknowns, from adapter facts."""

    subject: str
    supported: bool | None
    reason: str
    remedy: str
    critical: bool = True
    preparation: bool = False

    def __post_init__(self) -> None:
        if (
            not self.subject
            or not self.reason
            or (self.supported is not None and type(self.supported) is not bool)
            or type(self.critical) is not bool
            or type(self.preparation) is not bool
            or (self.preparation and self.supported is not True)
            or ((self.supported is not True or self.preparation) and not self.remedy)
        ):
            raise Problem(Reason.INVALID, "Incomplete or contradictory compatibility evidence")


@dataclass(frozen=True, slots=True)
class Compatibility:
    outcome: Outcome
    checks: tuple[Check, ...]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    preparations: tuple[str, ...]


def assess(checks: tuple[Check, ...]) -> Compatibility:
    """Unknown critical evidence blocks even when other constraints can be prepared."""
    blockers: list[str] = []
    warnings: list[str] = []
    preparations: list[str] = []
    if not checks:
        blockers.append("Missing compatibility evidence. Inspect the selected runtime and model")
    for check in checks:
        detail = f"{check.subject}: {check.reason}. {check.remedy}"
        if check.supported is False or (check.supported is None and check.critical):
            blockers.append(detail)
        elif check.supported is None:
            warnings.append(detail)
        elif check.preparation:
            preparations.append(detail)

    if any(check.supported is False for check in checks):
        outcome = Outcome.UNSUPPORTED
    elif blockers:
        outcome = Outcome.UNKNOWN
    elif preparations:
        outcome = Outcome.PREPARATION_REQUIRED
    else:
        outcome = Outcome.COMPATIBLE
    return Compatibility(outcome, checks, tuple(blockers), tuple(warnings), tuple(preparations))
