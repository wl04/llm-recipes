"""Read workload descriptors and access private reports without launching inference."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from llm_recipes.application.benchmarking import Descriptor
from llm_recipes.application.catalog import Resource
from llm_recipes.application.contracts import Observations


class Reports(Protocol):
    def list(self) -> tuple[Resource, ...]: ...
    def show(self, key: str) -> Resource: ...
    def export(self, key: str, target: Path, *, expected: str) -> None: ...


@dataclass(frozen=True, slots=True)
class Performance:
    store: str
    providers: tuple[Descriptor, ...]
    observations: Observations
    reports: Reports
    installable: str = ""
