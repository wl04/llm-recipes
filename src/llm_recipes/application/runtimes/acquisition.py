"""Resolve one runtime image from local evidence before requesting approval."""

import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal, Protocol

from llm_recipes.application.runtimes.bundles import Bundle, check_reference, check_sha256
from llm_recipes.domain.contracts import Problem, Reason, Review, Step, canonical


class Strategy(StrEnum):
    AUTO = "automatic"
    PREBUILT = "prebuilt"
    BUILD = "build"


@dataclass(frozen=True, slots=True)
class Runtime:
    bundle: str
    family: str
    release: str
    platform: str
    architecture: str
    features: tuple[str, ...]
    compatibility: str

    @classmethod
    def from_bundle(cls, bundle: Bundle) -> Runtime:
        return cls(
            bundle.sha256,
            bundle.family,
            bundle.release,
            bundle.platform,
            bundle.architecture,
            bundle.features,
            bundle.compatibility,
        )


@dataclass(frozen=True, slots=True)
class Scope:
    endpoint: str
    daemon: str
    route: Literal["direct", "cached"]

    def __post_init__(self) -> None:
        if not self.endpoint or not self.daemon or self.route not in ("direct", "cached"):
            raise Problem(Reason.INVALID, "Incomplete local image access scope")


def _check_id(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise Problem(Reason.INVALID, "Expected a full daemon image ID")


@dataclass(frozen=True, slots=True)
class Image:
    """Daemon observation. A base image has no runtime identity."""

    daemon: str
    id: str
    platform: str
    reference: str | None
    runtime: Runtime | None

    def __post_init__(self) -> None:
        _check_id(self.id)
        if self.reference is not None:
            check_reference(self.reference)


@dataclass(frozen=True, slots=True)
class Published:
    """An independently verified offer, never a claim made by the staged bundle."""

    runtime: Runtime
    reference: str
    image_id: str
    evidence: str
    size: int | None

    def __post_init__(self) -> None:
        check_reference(self.reference)
        _check_id(self.image_id)
        if not self.evidence or not self.evidence.strip():
            raise Problem(Reason.INVALID, "Missing image trust evidence")
        if self.size is not None and (type(self.size) is not int or self.size < 0):
            raise Problem(Reason.INVALID, "Invalid image size")


@dataclass(frozen=True, slots=True)
class Facts:
    scope: Scope
    local: tuple[Image, ...]
    published: Published | None


class Bundles(Protocol):
    def verify(self, expected: str) -> Bundle: ...


class Images(Protocol):
    """Read only local evidence. Enforce the exact endpoint, daemon and route on each call."""

    def snapshot(self, bundle: Bundle) -> Facts:
        """Report verified installations and cached trust decisions only, without network I/O."""
        ...

    def inspect(self, scope: Scope, image_id: str) -> Image: ...
    def pull(self, scope: Scope, reference: str, platform: str) -> str: ...
    def build(
        self,
        scope: Scope,
        bundle: Bundle,
        bases: tuple[Image, ...],
        *,
        network: Literal["none"],
        pull: Literal[False],
    ) -> str:
        """Use only declared inputs, verified base IDs and the sealed build context."""
        ...


@dataclass(frozen=True, slots=True)
class _Action:
    kind: Literal["reuse-image", "pull-image", "build-image", "pull-base", "reuse-base"]
    reference: str | None
    image_id: str | None
    evidence: str | None = None
    size: int | None = None

    def step(self, bundle: Bundle) -> Step:
        access = ("docker", "network") if self.kind.startswith("pull-") else ("docker",)
        return Step(
            self.kind,
            self.reference or bundle.sha256,
            inputs=(("image_id", self.image_id), ("evidence", self.evidence)),
            access=access,
            size=0 if self.kind.startswith("reuse-") else self.size,
        )


def _resolve(bundle: Bundle, strategy: Strategy, facts: Facts) -> tuple[_Action, ...]:
    if not isinstance(strategy, Strategy):
        raise Problem(Reason.INVALID, "Unsupported acquisition strategy")
    target = Runtime.from_bundle(bundle)
    local = sorted(
        (
            image
            for image in facts.local
            if image.daemon == facts.scope.daemon and image.platform == target.platform
        ),
        key=lambda image: (image.id, image.reference or ""),
    )
    offer = facts.published
    if offer is not None and offer.runtime != target:
        offer = None
    for image in local:
        if image.runtime != target:
            continue
        if strategy == Strategy.PREBUILT:
            if offer and image.reference == offer.reference and image.id == offer.image_id:
                return (_Action("reuse-image", image.reference, image.id, offer.evidence),)
        elif strategy == Strategy.AUTO or image.reference is None:
            return (_Action("reuse-image", image.reference, image.id),)
    if strategy != Strategy.BUILD and offer:
        return (_Action("pull-image", offer.reference, offer.image_id, offer.evidence, offer.size),)
    if strategy == Strategy.PREBUILT:
        return ()
    bases = []
    for reference in bundle.bases:
        check_reference(reference)
        cached = next((image for image in local if image.reference == reference), None)
        if cached:
            bases.append(_Action("reuse-base", reference, cached.id))
        else:
            bases.append(_Action("pull-base", reference, None))
    return (*bases, _Action("build-image", None, None))


def _plan(
    store: str,
    bundle: Bundle,
    strategy: Strategy,
    offline: bool,
    facts: Facts,
) -> tuple[Review, tuple[_Action, ...]]:
    actions = _resolve(bundle, strategy, facts)
    steps = tuple(action.step(bundle) for action in actions)
    blockers = []
    if not actions:
        blockers.append("No trusted matching published image; review a local build")
    if offline:
        blockers.extend(
            f"Not cached offline: {step.target}" for step in steps if "network" in step.access
        )
    review = Review(
        store,
        "runtimes.acquire",
        check_sha256(bundle.sha256),
        steps,
        facts=(
            ("strategy", strategy.value),
            ("resolved", actions[-1].kind if actions else None),
            ("runtime", canonical(asdict(Runtime.from_bundle(bundle)))),
            ("endpoint", facts.scope.endpoint),
            ("daemon", facts.scope.daemon),
            ("route", facts.scope.route),
        ),
        claims=(f"image:{facts.scope.daemon}:{bundle.sha256}",),
        offline=offline,
        blockers=tuple(blockers),
    )
    return review, actions


def preview(store: str, bundle: Bundle, strategy: Strategy, offline: bool, facts: Facts) -> Review:
    return _plan(store, bundle, strategy, offline, facts)[0]


def _require_image(images: Images, scope: Scope, expected: Image) -> None:
    if images.inspect(scope, expected.id) != expected:
        raise Problem(Reason.CHANGED, "Image identity mismatch", expected.id, "Review again")


def execute(
    store: str,
    expected: str,
    strategy: Strategy,
    offline: bool,
    approved: str,
    bundles: Bundles,
    images: Images,
) -> Image:
    bundle = bundles.verify(expected)
    if bundle.sha256 != expected:
        raise Problem(Reason.CHANGED, "Unexpected runtime bundle")
    facts = images.snapshot(bundle)
    review, actions = _plan(store, bundle, strategy, offline, facts)
    review.require(store, approved)
    scope = facts.scope
    bases: list[Image] = []
    for action in actions:
        if bundles.verify(expected) != bundle:
            raise Problem(Reason.CHANGED, "Runtime inputs changed", expected)
        if action.kind == "build-image":
            for base in bases:
                _require_image(images, scope, base)
            image_id = images.build(scope, bundle, tuple(bases), network="none", pull=False)
        elif action.kind in ("pull-image", "pull-base"):
            reference = check_reference(action.reference)
            image_id = images.pull(scope, reference, bundle.platform)
            if action.image_id is not None and action.image_id != image_id:
                raise Problem(Reason.CHANGED, "Pulled image ID differs from approval", reference)
        elif action.image_id is not None:
            image_id = action.image_id
        else:
            raise Problem(Reason.INVALID, "Missing approved image identity")
        is_base = action.kind in ("pull-base", "reuse-base")
        runtime = None if is_base else Runtime.from_bundle(bundle)
        result = Image(scope.daemon, image_id, bundle.platform, action.reference, runtime)
        _require_image(images, scope, result)
        if not is_base:
            return result
        bases.append(result)
    raise Problem(Reason.INVALID, "No final runtime image")
