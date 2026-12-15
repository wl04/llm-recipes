"""Explicit cleanup scopes. Forgetting a record never grants file removal."""

from dataclasses import asdict
from typing import Protocol

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Request, Row
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import decode

CLEANUP = "cleanup"
RESERVATION = "maintenance:cleanup"
HISTORY = "history"
FORGET = "forget"
STORAGE = "storage"
INSTALLATION = "installation"
MODES = (HISTORY, FORGET, STORAGE, INSTALLATION)
MAX_ITEMS = 32


class Inventory(Protocol):
    @property
    def store(self) -> str: ...
    def list(self, mode: str) -> tuple[Row, ...]: ...


def category(record: Resource) -> str:
    if record.kind == Kind.INSTALLATION:
        return INSTALLATION
    if record.kind in (Kind.CONVERSION, Kind.REPORT):
        return STORAGE
    if record.kind in (Kind.ARTIFACT, Kind.RELEASE) and record.ownership is not None:
        return STORAGE
    if record.kind == Kind.PROFILE:
        raise Problem(Reason.BLOCKED, "Remove profiles separately in Profiles", record.id)
    return FORGET


def request(mode: str, keys: tuple[str, ...]) -> Request:
    if (
        mode not in MODES
        or not 1 <= len(keys) <= MAX_ITEMS
        or any(not key or not key.isprintable() for key in keys)
        or len(set(keys)) != len(keys)
    ):
        raise Problem(Reason.INVALID, f"Select 1 to {MAX_ITEMS} distinct cleanup targets")
    return Request(CLEANUP, mode, (("selection", canonical(sorted(keys))),))


def selection(value: Request) -> tuple[str, ...]:
    raw = dict(value.options).get("selection")
    if not isinstance(raw, str) or value.operation != CLEANUP or len(value.options) != 1:
        raise Problem(Reason.INVALID, "Choose the exact cleanup scope")
    keys = decode(raw.encode())
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise Problem(Reason.INVALID, "Invalid cleanup selection")
    if request(value.target, tuple(keys)).options != value.options:
        raise Problem(Reason.INVALID, "Expected canonical cleanup selection")
    return tuple(keys)


def review(
    store: str, value: Request, steps: tuple[Step, ...], blockers: tuple[str, ...] = ()
) -> Review:
    keys = selection(value)
    if not blockers and tuple(step.target for step in steps) != keys:
        raise Problem(Reason.CHANGED, "Cleanup selection changed")
    size = None if any(s.size is None for s in steps) else sum(s.size or 0 for s in steps)
    result = Review(
        store,
        CLEANUP,
        value.target,
        steps,
        facts=(
            ("request", canonical(dict(value.options))),
            ("count", len(keys)),
            ("reclaimable_bytes", size),
        ),
        claims=(RESERVATION,),
        offline=value.offline,
        blockers=blockers,
        warnings=("Export any needed evidence before removal. This cannot be undone.",),
    )
    if len(canonical(asdict(result)).encode()) > 1 << 20:
        raise Problem(Reason.BLOCKED, "Cleanup evidence is too large; select fewer items")
    return result


def dispatched(step: Step, intent: str) -> Options:
    return (("dispatch", digest((intent, asdict(step)))),)


def removed(step: Step, intent: str) -> Options:
    return (("removed", step.target), ("operation", intent), ("proof", digest(asdict(step))))
