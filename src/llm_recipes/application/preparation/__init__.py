"""Adapter boundary for a resolved, pinned preparation request."""

from dataclasses import dataclass
from typing import Protocol

from llm_recipes.application.contracts import Estimate, Request
from llm_recipes.domain.contracts import Options, Problem, Reason, validate_options
from llm_recipes.domain.preparation import Need, Output, Work

INTENTS = ("prepare", "runtimes.build")


def verification_targets(request: Request) -> tuple[str, ...]:
    validate_options(request.options)
    if request.operation not in INTENTS or not request.target:
        raise Problem(Reason.INVALID, "Expected profile preparation or runtime build")
    targets = []
    for key, value in request.options:
        if request.operation != "prepare" or not key.startswith("verify:") or value is not True:
            raise Problem(Reason.INVALID, "Unexpected preparation option")
        profile = key.removeprefix("verify:")
        if not profile.isprintable() or not profile.strip():
            raise Problem(Reason.INVALID, "Expected an exact verification target")
        targets.append(profile)
    return tuple(sorted(targets))


@dataclass(frozen=True, slots=True)
class Target:
    needs: tuple[Need, ...]
    identity: Options
    settings: Options = ()
    compatibility: str = "compatible"
    estimate: Estimate | None = None
    claims: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_options(self.identity)
        validate_options(self.settings)
        if not self.identity or not self.needs:
            raise Problem(Reason.INVALID, "Missing preparation identity or requirements")
        if self.compatibility not in (
            "compatible",
            "preparation_required",
            "unsupported",
            "unknown",
        ):
            raise Problem(Reason.INVALID, "Unexpected compatibility result")


class Provider(Protocol):
    def resolve(self, request: Request) -> Target:
        """Pin inputs and producers independently of the availability of their outputs."""
        ...

    def inspect(self, work: Work) -> Output | None:
        """Verify identity and content; return None only for a confirmed miss."""
        ...

    def execute(self, work: Work, intent: str) -> Output:
        """Enforce bound inputs at use. FAILED means no unaccounted effect remains."""
        ...

    def recover(self, work: Work, intent: str) -> Output:
        """Verify the original intent and writer exit. FAILED confirms no outstanding effect."""
        ...
