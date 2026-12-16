"""Exact starter offers and the local package verification boundary."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid5

from llm_recipes.domain.contracts import Options, Step

from .acquisition import Runtime
from .bundles import Bundle, check_sha256


def family_id(store: str, family: str) -> str:
    return str(uuid5(UUID(store), "runtime:" + family))


def release_id(family: str, manifest: str) -> str:
    return str(uuid5(UUID(family), manifest))


@dataclass(frozen=True, slots=True)
class Starter:
    runtime: Runtime
    build_mode: str

    def family_id(self, store: str) -> str:
        return family_id(store, self.runtime.family)

    def release_id(self, store: str) -> str:
        return release_id(self.family_id(store), self.runtime.bundle)


def _registration_inputs(release: str, manifest: str) -> Options:
    return (("release_id", release), ("sha256", manifest), ("source", "launcher package"))


def registration_step(release: str, bundle: Bundle) -> Step:
    return Step(
        "register-packaged-bundle",
        f"bundle:{bundle.sha256}",
        _registration_inputs(release, bundle.sha256),
        size=bundle.manifest_size + sum(item.size for item in bundle.files),
        allow_reuse=True,
    )


def matches_registration(step: Step, release: str, manifest: str) -> bool:
    return (
        step.kind == "register-packaged-bundle"
        and step.target == f"bundle:{check_sha256(manifest)}"
        and dict(step.inputs) == dict(_registration_inputs(release, manifest))
        and not step.access
        and not step.requires
        and step.allow_reuse
    )


class Packaged(Protocol):
    def inspect(self, family: str, expected: str) -> Bundle: ...
    def publish(self, family: str, expected: str) -> tuple[Bundle, str | None]: ...
