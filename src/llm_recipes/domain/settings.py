"""Validation shared by release loading, review and execution."""

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter
from typing import Protocol

from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar, validate_options


class Descriptor(Protocol):
    """Only the fields that affect effective settings."""

    @property
    def key(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def default(self) -> Scalar: ...

    @property
    def minimum(self) -> int | None: ...

    @property
    def maximum(self) -> int | None: ...

    @property
    def multiple_of(self) -> int | None: ...

    @property
    def choices(self) -> tuple[Scalar, ...]: ...

    @property
    def requires(self) -> Options: ...


def _check(field: Descriptor, value: Scalar) -> None:
    kinds = {"int": int, "bool": bool, "str": str, "float": float, "choice": type(field.default)}
    if (
        value is None
        or type(value) is not kinds.get(field.kind)
        or (field.choices and value not in field.choices)
    ):
        raise Problem(Reason.INVALID, "Invalid setting type or choice", field.key)
    for bound in (field.minimum, field.maximum):
        if bound is not None and (type(bound) is not int or field.kind not in {"int", "float"}):
            raise Problem(Reason.INVALID, "Invalid setting bounds", field.key)
    if isinstance(value, int | float) and (
        (field.minimum is not None and value < field.minimum)
        or (field.maximum is not None and value > field.maximum)
    ):
        raise Problem(Reason.INVALID, "Setting outside release limits", field.key)
    multiple = field.multiple_of
    if multiple is not None:
        if (
            type(multiple) is not int
            or multiple < 1
            or field.kind != "int"
            or type(value) is not int
        ):
            raise Problem(Reason.INVALID, "Invalid setting increment", field.key)
        if value % multiple:
            raise Problem(Reason.INVALID, f"Expected a multiple of {multiple}", field.key)


def resolve(descriptors: Sequence[Descriptor], overrides: Options) -> Options:
    """Return a complete snapshot. Prerequisites gate departures from release defaults."""
    validate_options(overrides)
    defaults = tuple((field.key, field.default) for field in descriptors)
    validate_options(defaults)
    fields = {field.key: field for field in descriptors}
    values = dict(defaults)
    graph: TopologicalSorter[str] = TopologicalSorter()
    for field in descriptors:
        validate_options(field.requires)
        if (field.kind == "choice" and not field.choices) or len(set(field.choices)) != len(
            field.choices
        ):
            raise Problem(Reason.INVALID, "Invalid release choices", field.key)
        _check(field, field.default)
        for choice in field.choices:
            validate_options(((field.key, choice),))
            _check(field, choice)
        for key, required in field.requires:
            if key not in fields:
                raise Problem(Reason.INVALID, "Unknown prerequisite", field.key)
            _check(fields[key], required)
            graph.add(field.key, key)
    try:
        graph.prepare()
    except CycleError as error:
        raise Problem(Reason.INVALID, "Cyclic setting prerequisites") from error

    for key, value in overrides:
        if key not in fields:
            raise Problem(Reason.INVALID, "Unknown setting for this release")
        _check(fields[key], value)
        values[key] = value
    for field in descriptors:
        if values[field.key] != field.default and any(
            values[key] != required for key, required in field.requires
        ):
            raise Problem(Reason.CONFLICT, "Unmet setting prerequisite", field.key)
    return tuple(sorted(values.items()))
