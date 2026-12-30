"""Registered runtime pins, hypothetical switches and scoped native Jobs reviews."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Job, JobState, Operations, Request, Row, Snapshot
from llm_recipes.application.materials import Materials
from llm_recipes.application.preparation import Target
from llm_recipes.application.preparation.impact import project_update
from llm_recipes.application.profiles import Profile, Profiles, decode
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, canonical, digest
from llm_recipes.domain.json_input import decode as decode_json
from llm_recipes.domain.json_input import document

from . import updates
from .acquisition import Runtime, Strategy
from .bundles import check_sha256
from .requirements import BuildPreview
from .starters import matches_registration


@dataclass(frozen=True, slots=True)
class Consumer:
    id: str
    name: str
    revision: int
    installation: str | None

    @classmethod
    def from_profile(cls, profile: Profile) -> Consumer:
        return cls(profile.id, profile.draft.name, profile.revision, profile.draft.installation)


@dataclass(frozen=True, slots=True)
class Installation:
    """Recorded image, not a claim of current daemon availability."""

    id: str
    image: str
    daemon: str


@dataclass(frozen=True, slots=True)
class Release:
    id: str
    runtime: Runtime
    installations: tuple[Installation, ...]
    profiles: tuple[Consumer, ...]
    registered: bool = True

    @property
    def state(self) -> str:
        if self.installations:
            return "Built"
        return "Registered" if self.registered else "Available"


@dataclass(frozen=True, slots=True)
class Family:
    id: str
    name: str
    availability: updates.Availability
    releases: tuple[Release, ...]


@dataclass(frozen=True, slots=True)
class Comparison:
    profile: Consumer
    release_id: str
    impact: updates.Impact | None
    reason: str


@dataclass(frozen=True, slots=True)
class Selection:
    """Profiles opt into verification. An installation prohibits building any image."""

    release: Release
    strategy: Strategy = Strategy.AUTO
    profiles: tuple[Consumer, ...] = ()
    installation: Installation | None = None

    def _request(self) -> Request:
        if self.strategy == Strategy.PREBUILT:
            raise Problem(Reason.BLOCKED, "No trusted published runtime image is available")
        if self.strategy not in (Strategy.AUTO, Strategy.BUILD):
            raise Problem(Reason.INVALID, "Unknown installation strategy")
        if self.installation is not None:
            if not self.profiles:
                raise Problem(Reason.INVALID, "Select profiles to verify the image")
            if self.installation not in self.release.installations:
                raise Problem(Reason.CHANGED, "Installation does not match the selected release")
        if not self.profiles:
            return Request("runtimes.build", self.release.id)
        if len({p.id for p in self.profiles}) != len(self.profiles):
            raise Problem(Reason.INVALID, "Duplicate verification profile")
        if any(p not in self.release.profiles for p in self.profiles):
            raise Problem(Reason.CHANGED, "Profile does not match the selected release")
        options = tuple(("verify:" + p.id, True) for p in self.profiles)
        return Request("prepare", self.profiles[0].id, options)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise Problem(Reason.INVALID, "Incomplete runtime identity")
    return value


def _runtime(record: Resource) -> Runtime:
    raw = document(record.payload.encode())
    features = raw.get("features")
    if not isinstance(features, list) or raw.get("release") != record.label:
        raise Problem(Reason.CHANGED, "Invalid registered runtime metadata", record.id)
    return Runtime(
        check_sha256(raw.get("sha256")),
        _text(raw.get("family")),
        record.label,
        _text(raw.get("platform")),
        _text(raw.get("architecture")),
        tuple(_text(feature) for feature in features),
        _text(raw.get("compatibility")),
    )


def _installation(record: Resource, bundle: str) -> Installation:
    raw = document(record.payload.encode())
    image = _text(raw.get("image"))
    if raw.get("bundle") != bundle or not image.startswith("sha256:"):
        raise Problem(Reason.CHANGED, "Invalid registered installation", record.id)
    check_sha256(image.removeprefix("sha256:"))
    return Installation(record.id, image, _text(raw.get("daemon")))


def _matches(identity: Mapping[str, object], release: Release, daemon: str) -> bool:
    return (
        identity.get("release_id") == release.id
        and identity.get("release") == release.runtime.bundle
        and identity.get("bundle") == release.runtime.bundle
        and identity.get("daemon") == daemon
    )


def _image_slot(facts: Mapping[str, object], installation: Installation | None, daemon: str) -> str:
    resources = decode_json(_text(facts.get("resources")).encode())
    if not isinstance(resources, list):
        raise Problem(Reason.CHANGED, "Missing runtime evidence")
    slots = [
        _text(item.get("key"))
        for item in resources
        if isinstance(item, dict) and item.get("role") == "runtime"
    ]
    if len(slots) != 1:
        raise Problem(Reason.CHANGED, "Expected exactly one runtime image")
    if installation:
        pins = document(_text(facts.get("inputs")).encode())
        pin = pins.get(installation.id)
        if (
            slots[0] != installation.id
            or daemon != installation.daemon
            or not isinstance(pin, list)
            or len(pin) != 2
            or pin[0] != installation.image.removeprefix("sha256:")
        ):
            raise Problem(Reason.CHANGED, "Selected image is no longer pinned", installation.id)
    return slots[0]


def _guard_steps(selection: Selection, review: Review, daemon: str) -> None:
    facts = dict(review.facts)
    expected = {p.id: p for p in selection.profiles}
    runtime = _image_slot(facts, selection.installation, daemon)
    for step in review.steps:
        fields = dict(step.inputs)
        if step.kind == "build-image" and not selection.installation:
            if step.target == runtime and _matches(fields, selection.release, daemon):
                continue
        elif step.kind == "pull-base" and not selection.installation:
            if fields.get("installation") == runtime and fields.get("daemon") == daemon:
                continue
        elif step.kind == "register-packaged-bundle" and not selection.profiles:
            release = selection.release
            if not release.registered and matches_registration(
                step, release.id, release.runtime.bundle
            ):
                continue
        elif step.kind == "download" and selection.profiles:
            continue
        elif step.kind == "convert" and selection.profiles:
            if (
                runtime in step.requires
                and fields.get("release_id") == selection.release.id
                and fields.get("bundle") == selection.release.runtime.bundle
            ):
                continue
        elif step.kind == "verify":
            key = _text(fields.get("profile"))
            profile = expected.pop(key, None)
            identity = document(_text(facts.get(f"verify:{key}:identity")).encode())
            if (
                profile is not None
                and _matches(identity, selection.release, daemon)
                and type(identity.get("revision")) is int
                and identity.get("revision") == profile.revision
                and identity.get("installation") == profile.installation
                and profile.installation in (None, runtime)
                and fields.get("runtime") == runtime
                and runtime in step.requires
                and fields.get("lifecycle") == "temporary"
                and all(fields.get(k) == value for k, value in identity.items())
            ):
                continue
        raise Problem(Reason.CHANGED, "Effect outside selected runtime scope", step.target)
    if expected:
        raise Problem(Reason.CHANGED, "Missing selected verification targets")


@dataclass(frozen=True, slots=True)
class RuntimeWorkspace:
    materials: Materials
    profiles: Profiles
    project: Callable[[Profile, str], Target]
    installation: Callable[[str], str]
    observe_build: Callable[[Review, str], BuildPreview]

    def family(self, family_id: str) -> Family:
        """Read exact packaged offers and catalog evidence, without probing Docker."""
        families = self.materials.runtime_families()
        if family_id not in families:
            raise Problem(Reason.MISSING, "Runtime family not found", family_id)
        return self._family(family_id, families[family_id])

    def _family(self, family_id: str, name: str) -> Family:
        catalog = self.materials.models.catalog
        rows = []
        for record in catalog.consumers(family_id):
            if record.kind != Kind.RELEASE:
                continue
            runtime = _runtime(record)
            if runtime.family != name or record.inputs != (("family", family_id),):
                raise Problem(Reason.CHANGED, "Runtime family changed", record.id)
            consumers = catalog.consumers(record.id)
            installations = tuple(
                _installation(item, runtime.bundle)
                for item in consumers
                if item.kind == Kind.INSTALLATION
            )
            profiles = tuple(
                Consumer.from_profile(decode(item))
                for item in consumers
                if item.kind == Kind.PROFILE
            )
            rows.append(Release(record.id, runtime, installations, profiles))
        registered = {row.id for row in rows}
        store = self.materials.models.store
        rows.extend(
            Release(starter.release_id(store), starter.runtime, (), (), registered=False)
            for starter in self.materials.starters
            if starter.family_id(store) == family_id and starter.release_id(store) not in registered
        )
        availability = (
            updates.Availability.PINNED_ONLY
            if name == "radiance"
            else updates.Availability.UNAVAILABLE
        )
        return Family(family_id, name, availability, tuple(rows))

    def releases(self, family_id: str | None = None) -> tuple[Release, ...]:
        if family_id is not None:
            return self.family(family_id).releases
        return tuple(
            release
            for key, name in self.materials.runtime_families().items()
            for release in self._family(key, name).releases
        )

    def inventory(self) -> tuple[Row, ...]:
        rows = []
        for key, name in self.materials.runtime_families().items():
            family = self._family(key, name)
            registered = sum(r.registered for r in family.releases)
            built = sum(bool(r.installations) for r in family.releases)
            available = len(family.releases) - registered
            releases = tuple((r.id, r.runtime.release) for r in family.releases)
            details: Options = (
                ("available", available),
                ("releases", registered),
                ("installations", sum(len(r.installations) for r in family.releases)),
                ("profiles", sum(len(r.profiles) for r in family.releases)),
                *((r.id, f"{r.runtime.release} / {r.state}") for r in family.releases),
            )
            rows.append(
                Row(
                    key,
                    digest(asdict(family)),
                    family.name,
                    "Built" if built else "Registered" if registered else "Available",
                    f"{available} available / {registered} registered / {built} built",
                    details,
                    ("runtimes.build",) if releases else (),
                    releases,
                )
            )
        return tuple(rows)

    def release(self, key: str) -> Release:
        try:
            record = self.materials.models.catalog.get(key)
        except Problem as exc:
            starter = self.materials.starter(key)
            if exc.reason != Reason.MISSING or starter is None:
                raise
            family_id = starter.family_id(self.materials.models.store)
        else:
            if record.kind != Kind.RELEASE:
                raise Problem(Reason.INVALID, "Expected a runtime release")
            family_id = _text(dict(record.inputs).get("family"))
        family = self.family(family_id)
        for release in family.releases:
            if release.id == key:
                return release
        raise Problem(Reason.CHANGED, "Selected release is no longer available")

    def select(
        self,
        key: str,
        strategy: Strategy,
        targets: tuple[str, ...],
        installation: str | None,
    ) -> Selection:
        release = self.release(key)
        consumers = {p.id: p for p in release.profiles}
        images = {i.id: i for i in release.installations}
        try:
            profiles = tuple(consumers[target] for target in targets)
            image = images[installation] if installation is not None else None
        except KeyError as exc:
            raise Problem(Reason.CHANGED, "Select profiles and an image from this release") from exc
        return Selection(release, strategy, profiles, image)

    def compare(self, release: Release) -> tuple[Comparison, ...]:
        """Compare an explicit local proposal without implying it is newer or stable."""
        record = self.materials.models.catalog.get(release.id)
        if record.kind != Kind.RELEASE or _runtime(record) != release.runtime:
            raise Problem(Reason.CHANGED, "Selected runtime changed", release.id)
        family = self.family(_text(dict(record.inputs).get("family")))
        return tuple(
            self._comparison(profile, current, release)
            for current in family.releases
            for profile in current.profiles
        )

    def _comparison(self, profile: Consumer, current: Release, proposal: Release) -> Comparison:
        try:
            snapshot = self._profile(profile, current.id)
            baseline = self.project(snapshot, current.id)

            def resolve(_key: str, runtime: Runtime) -> Target:
                if runtime == current.runtime:
                    return baseline
                return self.project(snapshot, proposal.id)

            impact = project_update(
                updates.Profile(profile.id, current.runtime), proposal.runtime, resolve
            )
        except Problem as problem:
            if problem.reason == Reason.INTERACTIVE:
                raise
            return Comparison(profile, current.id, None, problem.detail)
        reason = "" if impact else "Cannot compare: missing or incompatible preparation evidence"
        return Comparison(profile, current.id, impact, reason)

    def _profile(self, selected: Consumer, release_id: str) -> Profile:
        profile = self.profiles.get(selected.id)
        if Consumer.from_profile(profile) != selected or profile.draft.release != release_id:
            raise Problem(Reason.CHANGED, "Selected profile changed", selected.id)
        return profile

    def preview(self, selection: Selection, operations: Operations, snapshot: Snapshot) -> Review:
        request = selection._request()
        for profile in selection.profiles:
            self._profile(profile, selection.release.id)
        installation = selection.installation
        if installation and self.installation(installation.id) != installation.image:
            raise Problem(Reason.CHANGED, "Selected image changed", installation.id)
        review = operations.preview(request, snapshot)
        self.guard(selection, review)
        return review

    def build_preview(
        self, selection: Selection, operations: Operations, snapshot: Snapshot
    ) -> BuildPreview:
        """Sample local requirements only after validating the selected build."""
        review = self.preview(selection, operations, snapshot)
        if review.operation != "runtimes.build" or not review.steps:
            return BuildPreview(review)
        return self.observe_build(review, selection.release.runtime.platform)

    def guard(self, selection: Selection, review: Review) -> None:
        """Check every replacement review against the original intent without doing I/O."""
        request = selection._request()
        facts = dict(review.facts)
        identity = document(_text(facts.get("identity")).encode())
        daemon = _text(identity.get("daemon"))
        if (
            review.store != self.materials.models.store
            or review.operation != request.operation
            or review.target != request.target
            or facts.get("request") != canonical(dict(request.options))
            or not _matches(identity, selection.release, daemon)
        ):
            raise Problem(Reason.CHANGED, "Review no longer matches the runtime selection")
        if selection.profiles and facts.get("identity") != facts.get(
            f"verify:{request.target}:identity"
        ):
            raise Problem(Reason.CHANGED, "Primary verification target changed")
        _guard_steps(selection, review, daemon)

    def reused_installation(self, review: Review) -> Installation:
        if (
            review.blockers
            or review.steps
            or review.store != self.materials.models.store
            or review.operation != "runtimes.build"
        ):
            raise Problem(Reason.CHANGED, "No verified installation in this review")
        release = self.release(review.target)
        facts = dict(review.facts)
        identity = document(_text(facts.get("identity")).encode())
        daemon = _text(identity.get("daemon"))
        if _matches(identity, release, daemon):
            slot = _image_slot(facts, None, daemon)
            for item in release.installations:
                if item.id == slot:
                    _image_slot(facts, item, daemon)
                    if self.installation(item.id) == item.image:
                        return item
        raise Problem(Reason.CHANGED, "The reviewed installation is unavailable")

    def completed_installation(self, job: Job) -> Installation:
        if (
            job.state != JobState.SUCCEEDED
            or job.review.store != self.materials.models.store
            or job.review.operation != "runtimes.build"
        ):
            raise Problem(Reason.CHANGED, "Build result unavailable")
        release = self.release(job.review.target)
        for step, progress in zip(job.review.steps, job.progress, strict=True):
            if step.kind != "build-image" or progress.state != "succeeded":
                continue
            outputs = dict(progress.outputs)
            fields = dict(step.inputs)
            if outputs.get("slot") != step.target or fields.get("bundle") != release.runtime.bundle:
                break
            image = "sha256:" + _text(outputs.get("proof"))
            for item in release.installations:
                if (
                    item.id == step.target
                    and item.daemon == fields.get("daemon")
                    and item.image == image
                    and self.installation(item.id) == image
                ):
                    return item
        raise Problem(Reason.CHANGED, "The completed build's installation is unavailable")

    def register(
        self, source: Path, digest: str, operations: Operations, snapshot: Snapshot
    ) -> Review:
        request = Request("runtimes.install", str(source), (("digest", check_sha256(digest)),))
        review = operations.preview(request, snapshot)
        self.guard_register(source, digest, review)
        return review

    def guard_register(self, source: Path, digest: str, review: Review) -> None:
        if (
            review.store != self.materials.models.store
            or review.operation != "runtimes.install"
            or review.target != digest
            or len(review.steps) != 1
            or review.steps[0].kind != "materialize-bundle"
            or review.steps[0].target != digest
            or dict(review.steps[0].inputs).get("sha256") != digest
            or dict(review.steps[0].inputs).get("source") != str(source)
        ):
            raise Problem(Reason.CHANGED, "Bundle registration changed")
