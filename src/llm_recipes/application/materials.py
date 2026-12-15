"""Plan and verify explicitly selected model inputs and local runtime releases."""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Request
from llm_recipes.application.models.registration import Models, publish_missing
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical


class Bundles(Protocol):
    def inspect(self, source: Path, expected: str) -> Bundle: ...
    def verify(self, expected: str) -> Bundle: ...
    def materialize(self, source: Path, expected: str) -> Bundle: ...


@dataclass(frozen=True)
class Materials:
    models: Models
    bundles: Bundles

    def plan(self, request: Request) -> Review:
        source = Path(request.target)
        if request.operation in ("models.add", "models.acquire") and not request.options:
            return self.models.preview(
                source, request.offline, acquire=request.operation == "models.acquire"
            )
        if request.operation == "runtimes.install":
            expected = dict(request.options).get("digest")
            if not isinstance(expected, str) or len(request.options) != 1:
                raise Problem(Reason.INVALID, "Expected exactly one trusted bundle digest")
            return self.bundles.inspect(source, expected).review(self.models.store, request.offline)
        raise Problem(Reason.UNSUPPORTED, "Unsupported operation or options")

    def _release(self, bundle: Bundle, intent: str, *, observed: bool) -> Options:
        family_id = str(uuid5(UUID(self.models.store), "runtime:" + bundle.family))
        release_id = str(uuid5(UUID(family_id), bundle.sha256))
        family = Resource(family_id, Kind.RUNTIME, bundle.family, "{}")
        payload = asdict(bundle)
        payload["source"] = str(bundle.source)
        release = Resource(
            release_id, Kind.RELEASE, bundle.release, canonical(payload), (("family", family_id),)
        )
        if observed:
            if self.models.catalog.get(release_id) != release:
                raise Problem(Reason.CHANGED, "Runtime identity changed")
        else:
            publish_missing(self.models.catalog, (family, release))
        return (("release", release_id), ("bundle", bundle.sha256), ("operation", intent))

    def execute(self, step: Step, intent: str) -> Options:
        if step.kind == "materialize-bundle":
            source = Path(str(dict(step.inputs)["source"]))
            bundle = self.bundles.materialize(source, step.target)
            return self._release(bundle, intent, observed=False)
        return self.models.perform(step)

    def observe(self, step: Step, intent: str) -> Options:
        if step.kind == "materialize-bundle":
            return self._release(self.bundles.verify(step.target), intent, observed=True)
        return self.models.perform(step, observe_only=True)
