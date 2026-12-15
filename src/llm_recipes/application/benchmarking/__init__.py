"""Benchmark providers describe load and normalize evidence, never manage services."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from llm_recipes.application.contracts import Connection
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Options, Problem, Reason

RUN = "benchmark"
INSTALL = "benchmark.install"
OPERATIONS = (RUN, INSTALL)


@dataclass(frozen=True, slots=True)
class Preset:
    name: str
    phases: tuple[str, ...]
    load: str


@dataclass(frozen=True, slots=True)
class Descriptor:
    name: str
    version: str
    presets: tuple[Preset, ...]


@dataclass(frozen=True, slots=True)
class Plan:
    provider: str
    version: str
    preset: Preset
    service: Connection
    argv: tuple[str, ...]
    tool: str
    requirements: Options = ()


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    value: float
    unit: str
    samples: int
    source: str

    def __post_init__(self) -> None:
        if (
            type(self.value) not in (int, float)
            or not math.isfinite(self.value)
            or type(self.samples) is not int
            or self.samples <= 0
            or not all((self.name, self.unit, self.source))
        ):
            raise Problem(Reason.INVALID, "Invalid benchmark measurement")


@dataclass(frozen=True, slots=True)
class Evidence:
    outcome: str
    schema: int | None = None
    corpus: str = ""
    completed: tuple[str, ...] = ()
    metrics: tuple[Metric, ...] = ()
    failures: int = 0
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.outcome not in ("complete", "partial", "failed", "cancelled", "unsupported")
            or type(self.failures) is not int
            or self.failures < 0
            or (
                self.outcome == "complete"
                and (self.failures or not self.completed or not self.metrics)
            )
            or (self.outcome not in ("complete", "partial") and self.metrics)
        ):
            raise Problem(Reason.INVALID, "Inconsistent benchmark evidence")


type Dispatch = Callable[[tuple[str, ...]], int]


class Provider(Protocol):
    def describe(self) -> Descriptor: ...
    def plan(self, service: Connection, preset: str) -> Plan: ...
    def execute(self, plan: Plan, verifier: Verifier, run: Dispatch) -> int: ...
    def read_result(self, plan: Plan, raw: bytes, code: int) -> Evidence: ...
