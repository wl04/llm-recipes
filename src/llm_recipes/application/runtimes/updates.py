"""Read-only release selection and per-profile impact of a hypothetical switch."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.domain.contracts import Problem, Reason


class Availability(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    PINNED_ONLY = "pinned-only"


@dataclass(frozen=True, slots=True)
class Candidate:
    """The family provider assigns increasing ranks and classifies stable releases."""

    runtime: Runtime
    rank: int
    stable: bool
    compatible: bool | None
    source: str

    def __post_init__(self) -> None:
        if (
            type(self.rank) is not int
            or type(self.stable) is not bool
            or not isinstance(self.compatible, bool | None)
            or not self.source.strip()
        ):
            raise Problem(Reason.INVALID, "Incomplete release evidence")


@dataclass(frozen=True, slots=True)
class Releases:
    family: str
    platform: str
    architecture: str
    features: tuple[str, ...]
    availability: Availability
    candidates: tuple[Candidate, ...]

    def matches(self, runtime: Runtime) -> bool:
        return (
            runtime.family == self.family
            and runtime.platform == self.platform
            and runtime.architecture == self.architecture
            and runtime.features == self.features
        )


def resolve(releases: Releases, exact: Runtime | None = None) -> Candidate:
    """Select a full pin or the unambiguous latest compatible stable release."""
    if releases.availability == Availability.STALE:
        raise Problem(Reason.CHANGED, "Release evidence is stale", releases.family, "Refresh")
    if releases.availability == Availability.UNAVAILABLE:
        raise Problem(Reason.UNAVAILABLE, "Release source unavailable", releases.family, "Retry")
    if exact is None and releases.availability == Availability.PINNED_ONLY:
        raise Problem(Reason.UNSUPPORTED, "An explicit pin is required", releases.family)
    candidates = [
        item
        for item in releases.candidates
        if releases.matches(item.runtime)
        and (item.stable if exact is None else item.runtime == exact)
    ]
    if exact is not None and not candidates:
        raise Problem(Reason.MISSING, "Pinned release unavailable", exact.bundle)
    eligible = [item for item in candidates if item.compatible is not False]
    if not eligible:
        raise Problem(Reason.UNSUPPORTED, "No compatible release", releases.family)
    highest = max(item.rank for item in eligible)
    newest = [item for item in eligible if item.rank == highest]
    if len(newest) != 1 or (exact is not None and len(candidates) != 1):
        raise Problem(Reason.CONFLICT, "Ambiguous release evidence", releases.family)
    selected = newest[0]
    if selected.compatible is None or not selected.runtime.compatibility:
        raise Problem(Reason.UNCERTAIN, "Compatibility evidence missing", releases.family)
    return selected


class Status(StrEnum):
    CURRENT = "current"
    AVAILABLE = "available"
    PINNED_ONLY = "pinned-only"
    CANNOT_COMPARE = "cannot-compare"


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    runtime: Runtime


@dataclass(frozen=True, slots=True)
class Impact:
    reused: tuple[str, ...]
    conversions: tuple[str, ...]
    restart: bool
    verification: bool


@dataclass(frozen=True, slots=True)
class ProfileImpact:
    profile: str
    impact: Impact | None


@dataclass(frozen=True, slots=True)
class Comparison:
    installed: Runtime
    status: Status
    proposal: Candidate | None
    reason: str
    profiles: tuple[ProfileImpact, ...]


def _proposal(current: Runtime, releases: Releases) -> tuple[Status, Candidate | None, str]:
    if not releases.matches(current):
        return Status.CANNOT_COMPARE, None, "Release evidence covers another target"
    if releases.availability == Availability.PINNED_ONLY:
        return Status.PINNED_ONLY, None, "An explicit pin is required"
    try:
        latest = resolve(releases)
    except Problem as problem:
        return Status.CANNOT_COMPARE, None, problem.detail
    installed = [item for item in releases.candidates if item.runtime == current]
    if len(installed) != 1:
        return Status.CANNOT_COMPARE, None, "Missing or ambiguous installed release rank"
    if latest.runtime == current:
        return Status.CURRENT, latest, ""
    if latest.rank <= installed[0].rank:
        return Status.CANNOT_COMPARE, None, "Stable release is not newer than the installation"
    return Status.AVAILABLE, latest, ""


def compare(
    installed: tuple[Runtime, ...],
    releases: Releases,
    profiles: tuple[Profile, ...],
    project: Callable[[Profile, Runtime], Impact | None] | None = None,
) -> tuple[Comparison, ...]:
    """Only the preparation planner can establish impact. None means unknown, not free."""
    rows = []
    for current in installed:
        status, proposal, reason = _proposal(current, releases)
        consumers = []
        for profile in sorted(profiles, key=lambda pin: pin.id):
            if profile.runtime != current:
                continue
            impact = None
            if status == Status.AVAILABLE and proposal is not None and project is not None:
                impact = project(profile, proposal.runtime)
            consumers.append(ProfileImpact(profile.id, impact))
        rows.append(Comparison(current, status, proposal, reason, tuple(consumers)))
    return tuple(rows)
