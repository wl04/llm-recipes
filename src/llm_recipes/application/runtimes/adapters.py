"""Immutable build, assessment and conversion evidence provided by trusted runtime adapters."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from llm_recipes.application.contracts import Setting
from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.preparation.assessment import Assessment, Inputs
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Options


class Build(Protocol):
    @property
    def recipe(self) -> str: ...
    @property
    def network(self) -> tuple[str, ...]: ...
    @property
    def size(self) -> int | None: ...
    @property
    def scratch(self) -> int | None: ...


class Conversion(Protocol):
    @property
    def role(self) -> str: ...
    @property
    def key(self) -> str: ...
    @property
    def files(self) -> tuple[ModelFile | PinnedFile, ...]: ...
    @property
    def argv(self) -> tuple[str, ...]: ...
    @property
    def outputs(self) -> tuple[str, ...]: ...
    @property
    def settings(self) -> Options: ...
    @property
    def size(self) -> int: ...
    @property
    def scratch(self) -> int: ...


class Plan(Protocol):
    @property
    def assessment(self) -> Assessment: ...
    @property
    def conversions(self) -> tuple[Conversion, ...]: ...
    @property
    def argv(self) -> tuple[str, ...]: ...
    @property
    def model_id(self) -> str: ...
    @property
    def port(self) -> int: ...


type Asset = Variant | PinnedFile
type Resolve = Callable[[Inputs, Options, Mapping[str, Asset], int | None, str], Plan]
type Convert = Callable[[Bundle, Variant, str, Options], tuple[Conversion, Callable[[Path], None]]]


@dataclass(frozen=True, slots=True)
class Adapter:
    settings: tuple[Setting, ...]
    build: Callable[[Bundle], Build]
    resolve: Resolve
    assets: tuple[tuple[str, str], ...] = ()  # role, enabling setting
    convert: Convert | None = None
    gpu_conversions: tuple[str, ...] = ()


type Select = Callable[[Bundle], Adapter]
