"""Plan and verify explicitly selected model inputs and local runtime releases."""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import GPU, Request, Row
from llm_recipes.application.models import Variant
from llm_recipes.application.models.local import read_selection
from llm_recipes.application.models.naming import registered_variant_name
from llm_recipes.application.models.registration import Models, publish_missing
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Review,
    Step,
    canonical,
    digest,
    validate_options,
)
from llm_recipes.domain.json_input import document


def _payload(bundle: Bundle) -> str:
    return canonical({**asdict(bundle), "source": str(bundle.source), "interface": 1})


def _size(artifact: Resource) -> int:
    size = document(artifact.payload.encode()).get("size")
    if artifact.kind != Kind.ARTIFACT or type(size) is not int or size < 0:
        raise Problem(Reason.INVALID, "Missing artifact size", artifact.id)
    return size


class Bundles(Protocol):
    def inspect(self, source: Path, expected: str) -> Bundle: ...
    def verify(self, expected: str) -> Bundle: ...
    def materialize(self, source: Path, expected: str) -> Bundle: ...
    def publish(self, source: Path, expected: str) -> tuple[Bundle, str | None]: ...
    def ownership(self, bundle: Bundle) -> str | None: ...


@dataclass(frozen=True)
class Materials:
    models: Models
    bundles: Bundles

    def inputs(self, variant: str, release: str, devices: tuple[GPU, ...]) -> Inputs:
        return Inputs(self.variant(variant), self.release(release), devices)

    def variant(self, key: str) -> Variant:
        return self.models.variant(key)

    def release(self, key: str) -> Bundle:
        release = self.models.catalog.get(key)
        if release.kind != Kind.RELEASE:
            raise Problem(Reason.INVALID, "Expected a runtime release")
        expected = document(release.payload.encode()).get("sha256")
        if not isinstance(expected, str):
            raise Problem(Reason.INVALID, "Missing bundle identity")
        bundle = self.bundles.verify(expected)
        if _payload(bundle) != release.payload:
            raise Problem(Reason.CHANGED, "Release metadata changed", key)
        return bundle

    def family(self, key: str) -> tuple[Resource, ...]:
        if self.models.catalog.get(key).kind != Kind.RUNTIME:
            raise Problem(Reason.INVALID, "Expected a runtime family")
        return tuple(r for r in self.models.catalog.consumers(key) if r.kind == Kind.RELEASE)

    def inventory(self, kind: Kind, *, build: bool = False) -> tuple[Row, ...]:
        """Read registered metadata only. Verify selected inputs separately at use."""
        rows = []
        for item in self.models.catalog.list(kind):
            releases: tuple[tuple[str, str], ...] = ()
            if kind == Kind.MODEL:
                summary, details = self._model_details(item)
            elif kind == Kind.RUNTIME:
                family = self.family(item.id)
                releases = tuple((entry.id, entry.label) for entry in family)
                summary, details = self._runtime_details(family)
            else:
                raise Problem(Reason.INVALID, "Expected model or runtime inventory")
            revision = (
                item.fingerprint if kind == Kind.MODEL else digest((item.fingerprint, details))
            )
            actions = ("runtimes.build",) if build and releases else ()
            rows.append(
                Row(
                    item.id, revision, item.label, "Registered", summary, details, actions, releases
                )
            )
        return tuple(rows)

    def _model_details(self, item: Resource) -> tuple[str, Options]:
        catalog = self.models.catalog
        variants = tuple(catalog.get(key) for _, key in item.inputs)
        files = {key for variant in variants for _, key in variant.inputs}
        artifacts = [catalog.get(key) for key in sorted(files)]
        total = sum(_size(artifact) for artifact in artifacts)
        owned = sum(bool(artifact.ownership) for artifact in artifacts)
        ownership = "external" if not owned else "managed" if owned == len(files) else "mixed"
        profiles = {
            r.id for v in variants for r in catalog.consumers(v.id) if r.kind == Kind.PROFILE
        }
        summary = f"{len(variants)} variants / {total} bytes / {ownership}"
        payload = document(item.payload.encode())
        source = payload.get("source")
        source_details: Options = (("Source", source),) if isinstance(source, str) else ()
        presentation = payload.get("presentation")
        names = tuple(registered_variant_name(presentation, v.id, v.label) for v in variants)
        summaries = tuple(
            f"{name.name} / Reported preparer: {name.preparer}" if name.preparer else name.name
            for name in names
        )
        if presentation is not None and len(summaries) == 1:
            summary = f"{summaries[0]} / {ownership} / {source}"
        return summary, (
            ("variants", len(variants)),
            ("bytes", total),
            ("ownership", ownership),
            ("profiles", len(profiles)),
            *source_details,
            *((f"Variant {index}", text) for index, text in enumerate(summaries, 1)),
            *((v.id, v.label) for v in variants),
        )

    def _runtime_details(self, releases: tuple[Resource, ...]) -> tuple[str, Options]:
        consumers = {r for release in releases for r in self.models.catalog.consumers(release.id)}
        installations = sum(r.kind == Kind.INSTALLATION for r in consumers)
        profiles = sum(r.kind == Kind.PROFILE for r in consumers)
        summary = f"{len(releases)} bundles / {installations} installations"
        return summary, (
            ("releases", len(releases)),
            ("installations", installations),
            ("profiles", profiles),
            *((r.id, r.label) for r in releases),
        )

    def plan(self, request: Request) -> Review:
        source = Path(request.target)
        if request.operation in ("models.add", "models.copy", "models.acquire"):
            validate_options(request.options)
            options = dict(request.options)
            if options.keys() - {"variants", "display_name"}:
                raise Problem(Reason.INVALID, "Expected selected model variants and display name")
            keys = read_selection(options["variants"]) if "variants" in options else ()
            name = options.get("display_name", "")
            if not isinstance(name, str):
                raise Problem(Reason.INVALID, "Expected a display name")
            return self.models.preview(
                source,
                request.offline,
                acquire=request.operation == "models.acquire",
                selected=keys,
                copy=request.operation == "models.copy",
                display_name=name if "display_name" in options else None,
            )
        if request.operation == "runtimes.install":
            expected = dict(request.options).get("digest")
            if not isinstance(expected, str) or len(request.options) != 1:
                raise Problem(Reason.INVALID, "Expected exactly one trusted bundle digest")
            return self.bundles.inspect(source, expected).review(self.models.store, request.offline)
        raise Problem(Reason.UNSUPPORTED, "Unsupported operation or options")

    def _release(self, bundle: Bundle, intent: str, ownership: str | None = None) -> Options:
        family_id = str(uuid5(UUID(self.models.store), "runtime:" + bundle.family))
        release_id = str(uuid5(UUID(family_id), bundle.sha256))
        family = Resource(family_id, Kind.RUNTIME, bundle.family, "{}")
        if ownership is None:
            try:
                prior = self.models.catalog.get(release_id)
            except Problem as exc:
                if exc.reason != Reason.MISSING:
                    raise
            else:
                if prior.ownership:
                    ownership = self.bundles.ownership(bundle)
        release = Resource(
            release_id,
            Kind.RELEASE,
            bundle.release,
            _payload(bundle),
            (("family", family_id),),
            ownership,
        )
        publish_missing(self.models.catalog, (family, release))
        return (("release", release_id), ("bundle", bundle.sha256), ("operation", intent))

    def execute(self, step: Step, intent: str) -> Options:
        if step.kind == "materialize-bundle":
            source = Path(str(dict(step.inputs)["source"]))
            try:
                bundle, ownership = self.bundles.publish(source, step.target)
            except Problem as exc:
                if exc.reason == Reason.UNCERTAIN:
                    raise
                raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
            try:
                return self._release(bundle, intent, ownership)
            except Problem as exc:
                raise Problem(
                    Reason.UNCERTAIN, "Verify bundle and catalog registration", step.target
                ) from exc
        return self.models.perform(step, intent)

    def recover(self, step: Step, intent: str) -> Options:
        if step.kind == "materialize-bundle":
            return self._release(self.bundles.verify(step.target), intent)
        return self.models.perform(step, intent, recover=True)
