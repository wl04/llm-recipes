"""Order exact resource prerequisites and budget sequential preparation effects."""

import re
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter

from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.json_input import document, fields


class State(StrEnum):
    REQUIRED = "required"
    MISSING = "missing"
    INCOMPLETE = "incomplete"
    VERIFIED = "verified"
    STALE = "stale"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MountPlan:
    """A slot binds a future source to a specific reviewed conversion output."""

    source: str
    target: str
    access: str
    slot: str = ""


@dataclass(frozen=True, slots=True)
class Need:
    role: str
    key: str
    state: State
    producer: Step | None = None
    proof: str = ""
    scratch: int | None = 0
    partial: int = 0
    reason: str = ""
    remedy: str = ""
    mounts: tuple[MountPlan, ...] = ()

    def __post_init__(self) -> None:
        if not self.role or not self.key or not isinstance(self.state, State):
            raise Problem(Reason.INVALID, "Expected a named resource with observed state")
        if self.state == State.VERIFIED:
            if not re.fullmatch("[0-9a-f]{64}", self.proof):
                raise Problem(Reason.INVALID, "Missing verified identity", self.key)
        elif self.proof:
            raise Problem(Reason.INVALID, "Unverified resource has a receipt", self.key)
        if self.scratch is not None and (type(self.scratch) is not int or self.scratch < 0):
            raise Problem(Reason.INVALID, "Invalid staging requirement", self.key)
        step = self.producer
        if step and (
            self.state in (State.VERIFIED, State.DISABLED, State.UNKNOWN)
            or step.target != self.key
            or len(set(step.requires)) != len(step.requires)
        ):
            raise Problem(Reason.INVALID, "Inconsistent resource producer", self.key)
        if (
            type(self.partial) is not int
            or self.partial < 0
            or (self.partial and (not step or step.size is None or self.partial > step.size))
        ):
            raise Problem(Reason.INVALID, "Invalid partial size", self.key)


def ordered(needs: tuple[Need, ...]) -> tuple[Need, ...]:
    slots: dict[str, Need] = {}
    for need in needs:
        if canonical(asdict(slots.setdefault(need.key, need))) != canonical(asdict(need)):
            raise Problem(Reason.INVALID, "Conflicting resource requirements", need.key)
    graph: TopologicalSorter[str] = TopologicalSorter()
    for key, item in slots.items():
        dependencies = item.producer.requires if item.producer else ()
        for dependency in dependencies:
            if dependency not in slots or slots[dependency].state == State.DISABLED:
                raise Problem(Reason.INVALID, "Undeclared or disabled prerequisite", dependency)
        graph.add(key, *dependencies)
    try:
        graph.prepare()
    except CycleError as exc:
        raise Problem(Reason.INVALID, "Preparation prerequisites contain a cycle") from exc
    result: list[Need] = []
    while graph.is_active():
        ready = sorted(graph.get_ready())
        result.extend(slots[key] for key in ready)
        graph.done(*ready)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Budget:
    transfer: int | None
    peak: int | None
    additional: int | None


def costs(needs: tuple[Need, ...]) -> Budget:
    """Count partials already on disk, retained outputs, and scratch for one step at a time."""
    baseline = sum(item.partial for item in needs)
    occupied = baseline
    peak: int | None = baseline
    transfer: int | None = 0
    for item in needs:
        step = item.producer
        if not step:
            if item.state not in (State.VERIFIED, State.DISABLED):
                peak = transfer = None
            continue
        if "network" in step.access and transfer is not None:
            if step.size is None or dict(step.inputs).get("transfer_unknown") is True:
                transfer = None
            else:
                transfer += step.size
        if step.size is None or item.scratch is None:
            peak = None
        elif peak is not None:
            occupied += step.size - item.partial
            peak = max(peak, occupied + item.scratch)
    return Budget(transfer, peak, None if peak is None else peak - baseline)


@dataclass(frozen=True, slots=True)
class Output:
    key: str
    proof: str
    producer: str = ""

    def __post_init__(self) -> None:
        if not self.key or not re.fullmatch("[0-9a-f]{64}", self.proof):
            raise Problem(Reason.INVALID, "Invalid resource evidence")

    def receipt(self) -> Options:
        return (("slot", self.key), ("proof", self.proof), ("producer", self.producer))


@dataclass(frozen=True, slots=True)
class Work:
    step: Step
    inputs: tuple[Output, ...]

    def __post_init__(self) -> None:
        if tuple(item.key for item in self.inputs) != self.step.requires:
            raise Problem(Reason.CHANGED, "Incomplete producer inputs", self.step.target)

    @property
    def identity(self) -> str:
        """Bind immutable outputs to the engine scope, leaving full access in the approval."""
        step = self.step
        options = dict(step.inputs)
        if step.kind not in ("pull-base", "build-image", "convert") or "engine" not in options:
            return digest(asdict(self))
        raw = options["engine"]
        if not isinstance(raw, str):
            raise Problem(Reason.INVALID, "Invalid engine evidence")
        keys = {"endpoint", "daemon", "route", "version"}
        engine = fields(document(raw.encode()), keys, "engine")
        version = engine.pop("version")
        if (
            engine.pop("route") not in ("direct", "cached")
            or not isinstance(version, str)
            or not re.fullmatch(r"[0-9]{1,3}\.[0-9]+\.[0-9]+[a-zA-Z0-9.+~-]*", version)
            or not all(isinstance(v, str) and v.strip() for v in engine.values())
        ):
            raise Problem(Reason.INVALID, "Invalid engine evidence")
        options["engine"] = canonical(engine)
        producer = replace(step, inputs=tuple(options.items()))
        inputs = self.inputs
        if step.kind == "build-image" and inputs:
            bundle, *bases = inputs
            if bundle.proof == options.get("bundle") and bundle.key == f"bundle:{bundle.proof}":
                # The job binds the registration receipt. The image binds the verified bytes,
                # whether the bundle was packaged or already registered.
                inputs = (replace(bundle, producer=""), *bases)
        return digest(asdict(Work(producer, inputs)))

    def require(self, result: Output) -> None:
        if result.key != self.step.target or result.producer != self.identity:
            raise Problem(Reason.CHANGED, "Output provenance does not match producer", result.key)
