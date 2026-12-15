"""Immutable, versioned records for the local resource graph."""

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Protocol

from llm_recipes.domain.contracts import Problem, Reason, canonical, digest
from llm_recipes.domain.json_input import document


class Kind(StrEnum):
    MODEL = "model"
    VARIANT = "variant"
    PROJECTOR_PIN = "projector_pin"
    ARTIFACT = "artifact"
    RUNTIME = "runtime"
    RELEASE = "release"
    INSTALLATION = "installation"
    CONVERSION = "conversion"
    PROFILE = "profile"
    INSTANCE = "instance"
    VERIFICATION = "verification"
    REPORT = "report"


@dataclass(frozen=True, slots=True)
class Resource:
    """The owning service validates the payload schema. Ownership is never inferred from a path."""

    id: str
    kind: Kind
    label: str
    payload: str
    inputs: tuple[tuple[str, str], ...] = ()
    ownership: str | None = None
    revision: int = 1
    schema: int = 1

    def __post_init__(self) -> None:
        if (
            type(self.schema) is not int
            or self.schema != 1
            or type(self.revision) is not int
            or not 0 < self.revision < 2**63
            or not isinstance(self.kind, Kind)
            or not isinstance(self.payload, str)
            or not isinstance(self.inputs, tuple)
            or not all(isinstance(edge, tuple) and len(edge) == 2 for edge in self.inputs)
        ):
            raise Problem(Reason.INVALID, "Invalid resource record")
        fields = (self.id, self.label, *(value for edge in self.inputs for value in edge))
        if self.ownership is not None:
            fields += (self.ownership,)
        if any(
            not isinstance(value, str) or not value.isprintable() or not value.strip()
            for value in fields
        ):
            raise Problem(Reason.INVALID, "Invalid resource identity")
        if self.inputs != tuple(sorted(set(self.inputs))) or any(
            key == self.id for _, key in self.inputs
        ):
            raise Problem(Reason.INVALID, "Invalid resource references")
        if canonical(document(self.payload.encode())) != self.payload:
            raise Problem(Reason.INVALID, "Expected canonical resource payload")

    @property
    def fingerprint(self) -> str:
        return digest(asdict(self))


class Resources(Protocol):
    def publish(self, records: tuple[Resource, ...]) -> None: ...
    def get(self, key: str) -> Resource: ...
    def consumers(self, key: str) -> tuple[Resource, ...]: ...
    def list(self, kind: Kind) -> tuple[Resource, ...]: ...
