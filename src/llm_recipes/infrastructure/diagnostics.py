"""Read-only diagnostics for saved selections and immutable launch snapshots."""

from dataclasses import asdict
from functools import partial
from pathlib import Path

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU
from llm_recipes.application.diagnostics import Check
from llm_recipes.application.materials import Materials
from llm_recipes.application.models import local_identity
from llm_recipes.application.models.pins import projector_pin
from llm_recipes.application.profiles import Profile
from llm_recipes.application.runtimes.bundles import Bundle, check_sha256
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.clients.managed import Clients
from llm_recipes.infrastructure.database.endpoints import Endpoint, Endpoints
from llm_recipes.infrastructure.docker.policy import Mount
from llm_recipes.infrastructure.preparation import Preparation
from llm_recipes.infrastructure.serving import Serving, connection


def _failure(subject: str, error: Problem, expected: str = "") -> Check:
    def fail() -> str:
        raise error

    return Check(subject, fail, expected)


def _gpu(preparation: Preparation, saved: GPU) -> Check:
    def observe() -> str:
        devices = [gpu for gpu in preparation.host.gpus() if gpu.claim == saved.claim]
        if not devices:
            raise Problem(Reason.MISSING, "Selected GPU not found")
        if len(devices) != 1:
            raise Problem(Reason.UNCERTAIN, "Ambiguous GPU identity")
        return canonical(asdict(devices[0]))

    return Check("gpu:selected", observe, canonical(asdict(saved)))


def _artifact(materials: Materials, subject: str, key: str | None) -> Check:
    if not key:
        return _failure(subject, Problem(Reason.MISSING, "No artifact selected"))
    models = materials.models
    try:
        record = models.catalog.get(key)
        if subject == "asset:projector" and record.kind == Kind.PROJECTOR_PIN:
            pin = projector_pin(record)

            def inspect_pin() -> str:
                if not models.available(pin):
                    raise Problem(Reason.MISSING, "Pinned projector not acquired")
                return pin.sha256

            return Check(subject, inspect_pin, pin.sha256)
        hashes = []
        for _, file in record.inputs:
            payload = document(models.catalog.get(file).payload.encode())
            value = payload.get("sha256")
            hashes.append(local_identity(payload) if value == "" else check_sha256(value))
    except Problem as error:
        return _failure(subject, error)

    def inspect_variant() -> str:
        files = materials.variant(key).files
        return canonical(sorted(file.sha256 or local_identity(asdict(file)) for file in files))

    return Check(subject, inspect_variant, canonical(sorted(hashes)))


def _bundle_digest(materials: Materials, key: str) -> str:
    release = materials.models.catalog.get(key)
    return check_sha256(document(release.payload.encode()).get("sha256"))


def _installation(preparation: Preparation, profile: Profile, bundle: Bundle) -> Check:
    images = preparation.native.images
    draft = profile.draft
    try:
        engine = images.docker.access()
        key = images.target(draft.release, bundle, engine).needs[-1].key
        if draft.installation is not None and key != draft.installation:
            return Check("installation", lambda: key, draft.installation)
        record = images.materials.models.catalog.get(key)
        image = document(record.payload.encode()).get("image")
        if not isinstance(image, str) or not image.startswith("sha256:"):
            raise Problem(Reason.INVALID, "Missing installation image identity")
        check_sha256(image[7:])
    except Problem as error:
        return _failure("installation", error, draft.installation or "")

    def inspect() -> str:
        images.docker.image(engine, image)
        return images.installation(key, engine)[1]

    return Check("installation", inspect, image)


def _client(clients: Clients, endpoint: Endpoint) -> tuple[Check, ...]:
    if not endpoint.clients:
        return ()
    key = f"llm-recipes-{endpoint.port}"
    try:
        expected = clients.bindings.fingerprint(endpoint, key)
    except Problem as error:
        return (_failure("client:pi", error),)
    return (Check("client:pi", lambda: clients.file.preview(key, expected, None).before, expected),)


def _binding(clients: Clients, profile: Profile) -> tuple[Check, ...]:
    try:
        endpoint = clients.bindings.find(f"port:{profile.draft.port}")
    except Problem as error:
        return () if error.reason == Reason.MISSING else (_failure("binding", error),)

    def proposed_service() -> str:
        inputs = dict(clients.instances.runtime.resolve(profile.id).inputs)
        if inputs["profile_revision"] != profile.revision:
            raise Problem(Reason.CHANGED, "Profile changed during inspection")
        return str(inputs["service"])

    checks = _client(clients, endpoint)
    if endpoint.instance or endpoint.intent or endpoint.leases:
        busy = Problem(Reason.CONFLICT, "Endpoint has an instance or pending work")
        return (*checks, _failure("binding", busy))
    return (*checks, Check("binding", proposed_service, endpoint.service))


def _profile(serving: Serving, clients: Clients, profile: Profile) -> tuple[Check, ...]:
    preparation = serving.preparation
    draft = profile.draft
    materials = preparation.native.images.materials

    def conversions() -> str:
        selected = preparation.select(profile.id)
        if selected.profile != profile:
            raise Problem(Reason.CHANGED, "Profile changed during inspection")
        outputs = serving.inputs(selected)
        return canonical({role: outputs[key].proof for role, key in selected.conversions})

    checks = [
        Check(
            "profile",
            lambda: preparation.profiles.get(profile.id).record().fingerprint,
            profile.record().fingerprint,
        ),
        _gpu(preparation, profile.hardware),
        Check("port", partial(preparation.host.check_port, draft.port)),
        _artifact(materials, "model", draft.model),
        Check("conversions", conversions),
        *_binding(clients, profile),
    ]
    expected = ""
    try:
        expected = _bundle_digest(materials, draft.release)
        bundle = materials.release(draft.release)
        adapter = preparation.adapter(bundle)
    except Problem as error:
        return (*checks, _failure("bundle", error, expected))
    assets = dict(draft.assets)
    settings = dict(profile.effective)
    return (
        Check("bundle", lambda: bundle.sha256, expected),
        _installation(preparation, profile, bundle),
        *checks,
        *(
            _artifact(materials, f"asset:{role}", assets.get(role))
            for role, setting in adapter.assets
            if settings.get(setting)
        ),
    )


def _mount(saved: Mount) -> Check:
    def observe() -> str:
        current = Mount.capture(Path(saved.source), saved.target)
        return f"{current.device}:{current.inode}"

    return Check(f"mount:{saved.target}", observe, f"{saved.device}:{saved.inode}")


def _conversion(preparation: Preparation, subject: str, key: str) -> Check:
    try:
        expected = preparation.profiles.catalog.get(key).fingerprint
    except Problem as error:
        return _failure(subject, error)

    def observe() -> str:
        record, _ = preparation.native.verify(key)
        return record.fingerprint

    return Check(subject, observe, expected)


def _mounted_content(
    preparation: Preparation, target: str, mounts: tuple[Mount, ...]
) -> tuple[Check, ...]:
    materials = preparation.native.images.materials
    try:
        snapshot = preparation.profiles.catalog.get(target)
        if snapshot.kind != Kind.INSTANCE:
            raise Problem(Reason.CHANGED, "Serving snapshot changed")
    except Problem as error:
        return (_failure("content", error),)

    refs = dict(snapshot.inputs)
    checks = [_artifact(materials, "model", refs.get("model"))]
    # Native draft files bind under /draft/; converted drafts bind the directory at /draft.
    if any(mount.target.startswith("/draft/") for mount in mounts):
        checks.append(_artifact(materials, "asset:draft", refs.get("draft")))
    checks.extend(
        _conversion(preparation, role, key)
        for role, key in snapshot.inputs
        if role.startswith("conversion:")
    )
    try:
        release = refs.get("release", "")
        expected = _bundle_digest(materials, release)
        checks.append(Check("bundle", lambda: materials.release(release).sha256, expected))
    except Problem as error:
        checks.append(_failure("bundle", error))
    return tuple(checks)


def _instance(serving: Serving, clients: Clients, target: str) -> tuple[Check, ...]:
    endpoint = clients.bindings.find(target)
    identity = endpoint.identity
    if not identity or identity.key != target:
        raise Problem(Reason.MISSING, "Instance no longer active")
    checks = _client(clients, endpoint)
    try:
        creation = serving.creation(target)
    except Problem as error:
        return (_failure("instance", error, identity.container), *checks)
    launch = creation.launch
    service = connection(identity, endpoint.port, launch)
    docker = serving.preparation.native.images.docker
    return (
        Check(
            "instance",
            lambda: serving.active(target).connection.instance.container,
            identity.container,
        ),
        Check("image", lambda: docker.image(creation.engine, launch.image), launch.image),
        *(_mount(mount) for mount in launch.mounts),
        *_mounted_content(serving.preparation, target, launch.mounts),
        *((_gpu(serving.preparation, launch.gpu),) if launch.gpu else ()),
        Check(
            "served_id",
            lambda: clients.instances.describe_connection(identity).served_id,
            service.served_id,
        ),
        *checks,
    )


def target_checks(
    preparation: Preparation, clients: Clients, scope: str, target: str
) -> tuple[Check, ...]:
    """Inspect one saved profile or exact active instance without taking action."""
    serving = Serving(preparation, Endpoints(clients.bindings.jobs.store))
    if scope == "profile":
        return _profile(serving, clients, preparation.profiles.get(target))
    if scope == "instance":
        return _instance(serving, clients, target)
    raise Problem(Reason.INVALID, "Expected a profile or instance")
