"""Reviewed Docker build closure and durable installation evidence."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from uuid import UUID

from llm_recipes.adapters.strata import Build
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Request
from llm_recipes.application.materials import Materials
from llm_recipes.application.models.registration import publish_missing
from llm_recipes.application.preparation import Target
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Need, Output, State, Work
from llm_recipes.infrastructure.docker import Docker, Engine

_GIB = 1 << 30


@dataclass(frozen=True)
class ManagedImages:
    materials: Materials
    docker: Docker
    describe: Callable[[Bundle], Build]

    def resolve(self, request: Request) -> Target:
        if request.operation != "runtimes.build":
            raise Problem(Reason.UNSUPPORTED, "Expected a runtime build")
        bundle = self.materials.release(request.target)
        return self.target(request.target, bundle, self.docker.access())

    def target(self, release: str, bundle: Bundle, engine: Engine) -> Target:
        build = self.describe(bundle)
        scope: Options = (
            ("engine", canonical(asdict(engine))),
            ("daemon", engine.daemon),
        )
        identity: Options = (
            *scope,
            ("bundle", bundle.sha256),
            ("release", bundle.sha256),
            ("release_id", release),
            ("sources", canonical(build.network)),
        )
        content = Need("bundle", f"bundle:{bundle.sha256}", State.VERIFIED, proof=bundle.sha256)
        needs = [content]
        for reference in bundle.bases:
            pull = Step(
                "pull-base",
                reference,
                (*scope, ("transfer_unknown", True)),
                size=32 * _GIB,
                access=("docker", "network"),
                allow_reuse=True,
            )
            needs.append(Need("base", reference, State.MISSING, pull, scratch=32 * _GIB))
        key = digest(("installation", bundle.sha256, engine.endpoint, engine.daemon))
        step = Step(
            "build-image",
            key,
            (*identity, ("recipe", build.recipe), ("transfer_unknown", True)),
            (content.key, *bundle.bases),
            size=64 * _GIB if build.size is None else build.size,
            access=("docker", "network") if build.network else ("docker",),
            allow_reuse=True,
        )
        needs.append(
            Need(
                "runtime",
                key,
                State.MISSING,
                step,
                scratch=64 * _GIB if build.scratch is None else build.scratch,
            )
        )
        return Target(
            tuple(needs),
            identity,
            warnings=(
                "Unmeasured Docker provisioning allowance: 32 GiB each for base and scratch, "
                "64 GiB each for image and build scratch. Actual usage can exceed this estimate.",
            ),
        )

    def _engine(self, step: Step) -> Engine:
        engine = self.docker.access()
        if canonical(asdict(engine)) != dict(step.inputs).get("engine"):
            raise Problem(Reason.CHANGED, "Reviewed Docker access changed")
        return engine

    def _base(self, work: Work, engine: Engine) -> Output | None:
        try:
            image = self.docker.base(engine, work.step.target)
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                return None
            raise
        return Output(work.step.target, image.removeprefix("sha256:"), work.identity)

    def installation(self, key: str, engine: Engine) -> tuple[Resource, str]:
        record = self.materials.models.catalog.get(key)
        if record.kind != Kind.INSTALLATION or not record.ownership:
            raise Problem(Reason.CHANGED, "Not a managed runtime installation")
        receipt = document(record.ownership.encode())
        raw = document(record.payload.encode())
        operation, bundle = receipt.get("operation"), raw.get("bundle")
        if (
            receipt.get("store") != self.materials.models.store
            or raw.get("daemon") != engine.daemon
            or raw.get("endpoint") != engine.endpoint
            or not isinstance(operation, str)
            or not isinstance(bundle, str)
        ):
            raise Problem(Reason.CHANGED, "Installation scope changed")
        image = self.docker.built(engine, bundle, operation)
        if image != raw.get("image"):
            raise Problem(Reason.CHANGED, "Installed runtime image changed")
        return record, image

    def inspect(self, work: Work) -> Output | None:
        engine = self._engine(work.step)
        if work.step.kind == "pull-base":
            return self._base(work, engine)
        if work.step.kind != "build-image":
            raise Problem(Reason.INVALID, "Unexpected image operation")
        try:
            self.materials.models.catalog.get(work.step.target)
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                return None
            raise
        record, image = self.installation(work.step.target, engine)
        if document(record.payload.encode()).get("producer") != work.identity:
            raise Problem(Reason.CHANGED, "Build inputs differ from installed image")
        return Output(record.id, image.removeprefix("sha256:"), work.identity)

    def _build(self, work: Work, intent: str, *, recover: bool) -> Output:
        step = work.step
        engine = self._engine(step)
        operation = UUID(intent).hex
        if step.kind == "pull-base":
            if not recover:
                self.docker.pull_base(engine, step.target)
            base = self._base(work, engine)
            if not base:
                raise Problem(Reason.UNCERTAIN, "No evidence of completed pull")
            return base
        release = str(dict(step.inputs)["release_id"])
        bundle = self.materials.release(release)
        reviewed = self.target(release, bundle, engine)
        if reviewed.needs[-1].producer != step or work.inputs[0].proof != bundle.sha256:
            raise Problem(Reason.CHANGED, "Build closure changed")
        if recover:
            image = self.docker.built(engine, bundle.sha256, operation)
        else:
            for pin in work.inputs[1:]:
                if self.docker.base(engine, pin.key) != "sha256:" + pin.proof:
                    raise Problem(Reason.CHANGED, "Base image changed")
            image = self.docker.build(
                engine,
                bundle.source,
                bundle.sha256,
                operation,
                network="network" in step.access,
            )
        record = Resource(
            step.target,
            Kind.INSTALLATION,
            bundle.release,
            canonical(
                {
                    "daemon": engine.daemon,
                    "endpoint": engine.endpoint,
                    "image": image,
                    "producer": work.identity,
                    "bundle": bundle.sha256,
                }
            ),
            (("release", release),),
            canonical({"store": self.materials.models.store, "operation": operation}),
        )
        try:
            publish_missing(self.materials.models.catalog, (record,))
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Verify installation publication") from exc
        return Output(step.target, image.removeprefix("sha256:"), work.identity)

    def execute(self, work: Work, intent: str) -> Output:
        try:
            return self._build(work, intent, recover=False)
        except Problem as exc:
            if exc.reason == Reason.UNCERTAIN:
                raise
            raise Problem(Reason.FAILED, exc.detail, exc.resource) from exc

    def recover(self, work: Work, intent: str) -> Output:
        try:
            return self._build(work, intent, recover=True)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Verify original image operation") from exc
