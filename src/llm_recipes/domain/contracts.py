"""Values exchanged by the planner, execution services and interfaces."""

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from enum import StrEnum

type Scalar = str | int | bool | float | None
type Options = tuple[tuple[str, Scalar], ...]


class Reason(StrEnum):
    INVALID = "invalid"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    INTERACTIVE = "interactive-required"
    UNSUPPORTED = "unsupported"
    CHANGED = "changed"
    CONFLICT = "conflict"
    BLOCKED = "blocked"
    UNCERTAIN = "uncertain"
    FAILED = "failed"


class Problem(Exception):
    """Supply safe text only. Chain the underlying exception for local debugging."""

    def __init__(self, reason: Reason, detail: str, resource: str = "", remedy: str = "") -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.resource = resource
        self.remedy = remedy


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def validate_options(values: Options) -> None:
    if not isinstance(values, tuple) or any(
        not isinstance(pair, tuple) or len(pair) != 2 for pair in values
    ):
        raise Problem(Reason.INVALID, "Invalid material fields")
    seen: set[str] = set()
    for key, value in values:
        if (
            not isinstance(key, str)
            or not key
            or key in seen
            or not isinstance(value, str | int | float | None)
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            raise Problem(Reason.INVALID, "Invalid material field")
        seen.add(key)


def _strings(values: tuple[str, ...]) -> bool:
    return isinstance(values, tuple) and all(isinstance(v, str) and v for v in values)


@dataclass(frozen=True, slots=True)
class Step:
    kind: str
    target: str
    inputs: Options = ()
    requires: tuple[str, ...] = ()
    size: int | None = None
    access: tuple[str, ...] = ()
    allow_reuse: bool = False

    def __post_init__(self) -> None:
        if (
            not _strings((self.kind, self.target))
            or not _strings(self.requires)
            or not _strings(self.access)
            or type(self.allow_reuse) is not bool
            or (self.size is not None and (type(self.size) is not int or self.size < 0))
        ):
            raise Problem(Reason.INVALID, "Invalid step or byte count")
        validate_options(self.inputs)


@dataclass(frozen=True, slots=True)
class Review:
    store: str
    operation: str
    target: str
    steps: tuple[Step, ...]
    facts: Options = ()
    claims: tuple[str, ...] = ()
    offline: bool = False
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    schema: int = 1

    def __post_init__(self) -> None:
        validate_options(self.facts)
        if (
            type(self.schema) is not int
            or self.schema != 1
            or type(self.offline) is not bool
            or not _strings((self.store, self.operation, self.target))
            or not _strings(self.blockers)
            or not _strings(self.warnings)
            or not isinstance(self.steps, tuple)
            or not all(isinstance(step, Step) for step in self.steps)
        ):
            raise Problem(Reason.INVALID, "Invalid review material")
        if not _strings(self.claims) or len(set(self.claims)) != len(self.claims):
            raise Problem(Reason.INVALID, "Invalid resource claim")

    @property
    def digest(self) -> str:
        material = asdict(self)
        del material["warnings"]
        return digest(material)

    def require(self, store: str, approved: str) -> None:
        """Check a freshly resolved review against the caller's exact approval."""
        if store != self.store or not store:
            raise Problem(Reason.CONFLICT, "Different resource authority")
        if self.digest != approved:
            raise Problem(Reason.CHANGED, "Review changed", self.target, "Review again")
        if self.blockers or not self.steps:
            raise Problem(Reason.BLOCKED, self.blockers[0] if self.blockers else "No work needed")
        if self.offline and any("network" in step.access for step in self.steps):
            raise Problem(Reason.BLOCKED, "Upstream access required in offline mode")
