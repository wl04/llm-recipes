"""Bounded, non-coercing primitives for versioned JSON at trust boundaries."""

import json
import math
from typing import Never

from .contracts import Problem, Reason


def _invalid(*_: object) -> Never:
    raise Problem(Reason.INVALID, "Invalid JSON document")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        _invalid()
    return result


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        _invalid()
    return value


def _check(value: object, depth: int) -> None:
    if depth > 32:
        _invalid()
    if isinstance(value, dict):
        for key, child in value.items():
            key.encode("utf-8")
            _check(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check(child, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")


def decode(raw: bytes, *, limit: int = 1 << 20) -> object:
    if len(raw) > limit:
        _invalid()
    try:
        value: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_float=_finite,
            parse_constant=_invalid,
        )
        _check(value, 0)
    except (ValueError, RecursionError) as exc:
        raise Problem(Reason.INVALID, "Invalid JSON document") from exc
    return value


def document(raw: bytes, *, limit: int = 1 << 20) -> dict[str, object]:
    value = decode(raw, limit=limit)
    if not isinstance(value, dict):
        _invalid()
    return value


def fields(value: object, keys: set[str], location: str) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise Problem(Reason.INVALID, f"Missing or unexpected field at {location}")
    return value


def positive_integer(value: object, location: str) -> int:
    if type(value) is not int or value < 1:
        raise Problem(Reason.INVALID, f"Expected a positive integer at {location}")
    return value
