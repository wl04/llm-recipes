"""Reviewed Docker build closure and durable installation evidence."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from uuid import UUID

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Request
from llm_recipes.application.materials import Materials
from llm_recipes.application.models.registration import publish_missing
from llm_recipes.application.preparation import Target
from llm_recipes.application.runtimes.adapters import Build
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.application.runtimes.docker_build import PROVISIONING_WARNINGS
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.application.runtimes.starters import (
    Starter,
    matches_registration,
    registration_step,
)
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Need, Output, State, Work
from llm_recipes.infrastructure.docker import Docker, Engine
from llm_recipes.infrastructure.docker.buildx import BuildFailed

from .layers import estimate

_GIB = 1 << 30


@dataclass(frozen=True)
class ManagedImages:
    materials: Materials
    docker: Docker
    describe: Callable[[Bundle], Build]

    def resolve(self, request: Request) -> Target:
        if request.operation != "runtimes.build":
            raise Problem(Reason.UNSUPPORTED, "Expected a runtime build")
        starter = self.materials.starter(request.target)
        if starter is None:
            bundle = self.materials.release(request.target)
            return self.target(request.target, bundle, self.docker.access())
        registered = self.materials.registered_starter(starter)
        bundle = registered or self.materials.inspect_starter(starter)
        target = self.target(request.target, bundle, self.docker.access())
        content = target.needs[0]
        registration = registration_step(request.target, bundle)
        # Inspection projects an already registered bundle to verified evidence. Keep the
        # same producer in the graph after registration so an admitted Job can continue.
        return replace(
            target,
            needs=(
                Need(
                    "bundle", content.key, State.REQUIRED, registration, scratch=registration.size
                ),
                *target.needs[1:],
            ),
            claims=(*target.claims, content.key),
            identity=(*target.identity, ("build_mode", starter.build_mode)),
        )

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
        key = digest(("installation", bundle.sha256, engine.endpoint, engine.daemon))
        content = Need("bundle", f"bundle:{bundle.sha256}", State.VERIFIED, proof=bundle.sha256)
        needs = [content]
        for reference in bundle.bases:
            pull = Step(
                "pull-base",
                reference,
                (*scope, ("installation", key), ("transfer_unknown", True)),
                size=32 * _GIB,
                access=("docker", "network"),
                allow_reuse=True,
            )
            needs.append(Need("base", reference, State.MISSING, pull, scratch=32 * _GIB))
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
            warnings=PROVISIONING_WARNINGS,
        )

    def observe_build(self, review: Review, platform: str) -> BuildPreview:
        """Use only local evidence on the reviewed route. Never prompt or pull."""
        build = next((step for step in review.steps if step.kind == "build-image"), None)
        if build is None:
            return BuildPreview(review)
        raw = dict(build.inputs).get("engine")
        scope = document(raw.encode()) if isinstance(raw, str) else {}
        match scope:
            case {
                "endpoint": str(endpoint),
                "daemon": str(daemon),
                "route": str(route),
                "version": str(version),
            } if route in ("direct", "cached"):
                engine = Engine(
                    endpoint, daemon, "direct" if route == "direct" else "cached", version
                )
            case _:
                return BuildPreview(review)

        def cached(reference: str) -> str | None:
            try:
                return self.docker.base(engine, reference)
            except Problem:
                # Only proven cache hits reduce the upper bound.
                return None

        pulls = tuple(step.target for step in review.steps if step.kind == "pull-base")
        return BuildPreview(review, self.docker.capacity(engine), estimate(pulls, platform, cached))

    def _engine(self, step: Step, *, dispatch: bool = False) -> Engine:
        engine = self.docker.access()
        raw = dict(step.inputs).get("engine")
        if not isinstance(raw, str):
            raise Problem(Reason.INVALID, "Missing Docker evidence")
        scope = document(raw.encode())
        engine.require_scope(scope.get("endpoint"), scope.get("daemon"))
        if dispatch and canonical(asdict(engine)) != raw:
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

    def _closure(self, release: str, bundle: Bundle, engine: Engine, bases: object) -> Work:
        if not isinstance(bases, dict) or bases.keys() != set(bundle.bases):
            raise Problem(Reason.CHANGED, "Missing or unexpected build provenance")
        content, *pulls, runtime = self.target(release, bundle, engine).needs
        pins = [Output(content.key, content.proof)]
        for base in pulls:
            proof = bases[base.key]
            if not isinstance(proof, str) or not base.producer:
                raise Problem(Reason.CHANGED, "Invalid base image evidence", base.key)
            pins.append(Output(base.key, proof, Work(base.producer, ()).identity))
        if not runtime.producer:
            raise Problem(Reason.CHANGED, "Missing build recipe")
        return Work(runtime.producer, tuple(pins))

    def _verify(self, record: Resource, engine: Engine) -> tuple[str, Work]:
        if record.kind != Kind.INSTALLATION or not record.ownership:
            raise Problem(Reason.CHANGED, "Not a managed runtime installation")
        receipt = document(record.ownership.encode())
        raw = document(record.payload.encode())
        operation = receipt.get("operation")
        release = dict(record.inputs).get("release")
        if (
            receipt.get("store") != self.materials.models.store
            or raw.get("daemon") != engine.daemon
            or raw.get("endpoint") != engine.endpoint
            or not isinstance(operation, str)
            or not release
            or record.inputs != (("release", release),)
        ):
            raise Problem(Reason.CHANGED, "Installation scope changed")
        bundle = self.materials.release(release)
        closure = self._closure(release, bundle, engine, raw.get("bases"))
        if (
            raw.get("bundle") != bundle.sha256
            or record.id != closure.step.target
            or raw.get("producer") != closure.identity
        ):
            raise Problem(Reason.CHANGED, "Build inputs differ from installed image")
        image = self.docker.built(engine, bundle.sha256, operation)
        if image != raw.get("image"):
            raise Problem(Reason.CHANGED, "Installed runtime image changed")
        return image, closure

    def installation(self, key: str, engine: Engine) -> tuple[Resource, str]:
        record = self.materials.models.catalog.get(key)
        image, _ = self._verify(record, engine)
        return record, image

    def _starter(self, work: Work) -> Starter:
        scope = dict(work.step.inputs)
        release = scope.get("release_id")
        starter = self.materials.starter(release) if isinstance(release, str) else None
        if starter is None or not matches_registration(
            work.step, starter.release_id(self.materials.models.store), starter.runtime.bundle
        ):
            raise Problem(Reason.CHANGED, "Packaged bundle selection changed", work.step.target)
        return starter

    def _register(self, work: Work, intent: str, *, recover: bool) -> Output:
        starter = self._starter(work)
        if recover:
            self.materials.recover_starter(starter, intent)
        else:
            self.materials.register_starter(starter, intent)
        return Output(work.step.target, starter.runtime.bundle, work.identity)

    def inspect(self, work: Work) -> Output | None:
        step = work.step
        if step.kind == "register-packaged-bundle":
            starter = self._starter(work)
            if self.materials.registered_starter(starter) is None:
                return None
            return Output(step.target, starter.runtime.bundle, work.identity)
        engine = self._engine(step)
        if step.kind not in ("pull-base", "build-image"):
            raise Problem(Reason.INVALID, "Unexpected image operation")
        pull = step.kind == "pull-base"
        key = dict(step.inputs).get("installation") if pull else step.target
        if not isinstance(key, str):
            raise Problem(Reason.INVALID, "Missing installation scope")
        try:
            record = self.materials.models.catalog.get(key)
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                return self._base(work, engine) if pull else None
            raise
        image, closure = self._verify(record, engine)
        if pull:
            for pin in closure.inputs[1:]:
                if pin.key == step.target:
                    work.require(pin)
                    return pin
            raise Problem(Reason.CHANGED, "Unexpected base image", step.target)
        if closure.identity != work.identity:
            raise Problem(Reason.CHANGED, "Build inputs differ from installed image")
        return Output(record.id, image.removeprefix("sha256:"), work.identity)

    def _build(self, work: Work, intent: str, *, recover: bool) -> Output:
        step = work.step
        engine = self._engine(step, dispatch=not recover)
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
        bases = {pin.key: pin.proof for pin in work.inputs[1:]}
        if self._closure(release, bundle, engine, bases).identity != work.identity:
            raise Problem(Reason.CHANGED, "Build closure changed")
        if recover:
            image = self.docker.built(engine, bundle.sha256, operation, reconcile=bundle.source)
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
                    "bases": bases,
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
            if work.step.kind == "register-packaged-bundle":
                return self._register(work, intent, recover=False)
            return self._build(work, intent, recover=False)
        except Problem as exc:
            if exc.reason == Reason.UNCERTAIN:
                raise
            raise Problem(Reason.FAILED, exc.detail, exc.resource) from exc

    def recover(self, work: Work, intent: str) -> Output:
        if work.step.kind == "register-packaged-bundle":
            return self._register(work, intent, recover=True)
        try:
            return self._build(work, intent, recover=True)
        except BuildFailed as exc:
            try:
                self.materials.models.catalog.get(work.step.target)
            except Problem as lookup:
                if lookup.reason == Reason.MISSING:
                    raise exc from None
                raise Problem(Reason.UNCERTAIN, lookup.detail) from lookup
            raise Problem(Reason.UNCERTAIN, "Check the recorded installation") from exc
        except Problem as exc:
            if work.step.kind == "build-image":
                raise Problem(Reason.UNCERTAIN, exc.detail) from exc
            raise Problem(Reason.UNCERTAIN, "Verify original image operation") from exc
