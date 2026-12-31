"""Resolve a saved selection into the shared preparation graph and exact launch inputs."""

from dataclasses import asdict, dataclass, replace

from llm_recipes.application.contracts import Request
from llm_recipes.application.models import Variant
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.preparation import Target, verification_targets
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.application.profiles import DeviceChanged, Profile, Profiles
from llm_recipes.application.profiles.workspace import resolve_plan
from llm_recipes.application.runtimes.adapters import Plan, Select
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Problem, Reason, Step, canonical, digest
from llm_recipes.domain.preparation import Need, Output, State, Work, ordered
from llm_recipes.infrastructure.docker.policy import Engine
from llm_recipes.infrastructure.docker.views import conversion_view, serving_view
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.storage import projectors
from llm_recipes.infrastructure.storage.native import Native
from llm_recipes.infrastructure.temporary import Temporary, verification_step


@dataclass(frozen=True)
class Selected:
    profile: Profile
    inputs: Inputs
    engine: Engine
    plan: Plan
    target: Target
    installation: str
    conversions: tuple[tuple[str, str], ...]
    draft: Variant | None


@dataclass(frozen=True)
class Preparation:
    profiles: Profiles
    host: LinuxHost
    native: Native
    adapter: Select
    verifier: Verifier

    def select(self, key: str) -> Selected:
        return self._select(self.profiles.get(key))

    def project(self, profile: Profile, release: str) -> Target:
        if release != profile.draft.release:
            draft = replace(profile.draft, release=release, installation=None)
            profile = self.profiles.preview(draft, profile)
        return self._select(profile).target

    def _select(self, profile: Profile) -> Selected:
        draft = profile.draft
        images = self.native.images
        materials = images.materials
        devices = tuple(d for d in self.host.gpus() if d.claim == draft.device)
        if devices != (profile.hardware,):
            raise DeviceChanged(Reason.CHANGED, "Review the selected GPU again")
        evidence, adapter, plan = resolve_plan(materials, profile, self.adapter, self.host.memory)
        inputs = evidence.inputs
        variants = {"pack": inputs.variant, **dict(evidence.assets)}
        ids = {"pack": draft.model, **dict(draft.assets)}
        engine = images.docker.access()
        runtime = images.target(draft.release, inputs.bundle, engine)
        installation = runtime.needs[-1].key
        if draft.installation is not None:
            if draft.installation != installation:
                raise Problem(Reason.CHANGED, "Different runtime installation selected")
            images.installation(installation, engine)
        needs = list(runtime.needs)
        for role, variant in variants.items():
            label = "model" if role == "pack" else role
            if isinstance(variant, PinnedFile):
                partial = materials.models.partial_size(variant)
                needs.append(projectors.prerequisite(variant, partial))
                continue
            needs.append(Need(label, ids[role], State.VERIFIED, proof=digest(asdict(variant))))
        conversions = []
        for conversion in plan.conversions:
            role = conversion.role
            variant = variants[role]
            pin = isinstance(variant, PinnedFile)
            source = variant.sha256 if isinstance(variant, PinnedFile) else ids[role]
            files = (variant,) if isinstance(variant, PinnedFile) else variant.files
            if conversion.files != files:
                raise Problem(Reason.CHANGED, "Conversion inputs differ from selection")
            gpu = role in adapter.gpu_conversions
            recipe = ("conversion", installation, ids[role], conversion.key)
            slot = digest((*recipe, draft.device) if gpu else recipe)
            step = Step(
                "convert",
                slot,
                (
                    ("engine", canonical(asdict(engine))),
                    ("bundle", inputs.bundle.sha256),
                    ("release_id", draft.release),
                    ("role", role),
                    ("conversion", conversion.key),
                    ("conversion_settings", canonical(dict(conversion.settings)))
                    if gpu
                    else ("compat_bf16", dict(conversion.settings).get("compat_bf16")),
                    ("argv", canonical(conversion.argv)),
                    ("outputs", canonical(conversion.outputs)),
                    ("inputs", canonical([f.name for f in conversion.files])),
                    *((("projector_pin", ids[role]),) if pin else ()),
                    *(
                        (
                            ("device", draft.device),
                            ("gpu", canonical(asdict(profile.hardware))),
                        )
                        if gpu
                        else ()
                    ),
                ),
                (source, installation),
                size=conversion.size,
                access=("docker", "network-none", "gpu") if gpu else ("docker", "network-none"),
                allow_reuse=True,
            )
            mounts = conversion_view(
                files, inputs.bundle.source, self.native.jobs.store.roots.data, slot
            )
            needs.append(
                Need(
                    "conversion",
                    slot,
                    State.REQUIRED,
                    step,
                    scratch=conversion.scratch,
                    mounts=mounts,
                )
            )
            conversions.append((role, slot))
        effective = dict(profile.effective)
        for role, setting in adapter.assets:
            if role in variants:
                continue
            if effective.get(setting) is False:
                needs.append(Need(role, "disabled:" + role, State.DISABLED))
            else:
                needs.append(
                    Need(
                        role,
                        "missing:" + role,
                        State.MISSING,
                        reason=f"No {role} selected",
                        remedy=f"Select a {role} or disable {setting} in Profiles",
                    )
                )
        identity = (
            *runtime.identity,
            ("revision", profile.revision),
            ("device", draft.device),
            ("endpoint", f"127.0.0.1:{draft.port}"),
            ("served_id", draft.served_id),
            ("model", digest(asdict(inputs.variant))),
            ("installation", draft.installation),
        )
        target = replace(runtime, needs=tuple(needs), identity=identity, settings=profile.effective)
        draft_variant = variants.get("draft")
        if isinstance(draft_variant, PinnedFile):
            raise Problem(Reason.UNSUPPORTED, "Select an existing draft variant")
        return Selected(
            profile,
            inputs,
            engine,
            plan,
            plan.assessment.apply(target),
            installation,
            tuple(conversions),
            draft_variant,
        )

    def resolve(self, request: Request) -> Target:
        if request.operation == "runtimes.build":
            return self.native.images.resolve(request)
        profiles = verification_targets(request)
        base = self.select(request.target)
        if not profiles:
            return base.target
        needs = list(base.target.needs)
        for key in profiles:
            selected = base if key == request.target else self.select(key)
            if selected.installation != base.installation:
                raise Problem(Reason.CHANGED, "Verification requires the selected runtime", key)
            needs.extend(selected.target.needs)
            step = verification_step(selected)
            mounts = serving_view(selected, self.native.jobs.store.roots.data)
            needs.append(Need("verification", step.target, State.REQUIRED, step, mounts=mounts))
        return replace(base.target, needs=ordered(tuple(needs)))

    def inspect(self, work: Work) -> Output | None:
        if work.step.kind == "download":
            return projectors.inspect(self.native.images.materials.models, work)
        if work.step.kind == "verify":
            return Temporary(self, work).inspect()
        if work.step.kind == "convert":
            return self.native.inspect(work)
        return self.native.images.inspect(work)

    def execute(self, work: Work, intent: str) -> Output:
        if work.step.kind == "download":
            return projectors.acquire(self.native.images.materials.models, work, intent)
        if work.step.kind == "verify":
            return Temporary(self, work).execute(intent=intent)
        if work.step.kind == "convert":
            return self.native.run(work, intent)
        return self.native.images.execute(work=work, intent=intent)

    def recover(self, work: Work, intent: str) -> Output:
        if work.step.kind == "download":
            return projectors.acquire(
                self.native.images.materials.models, work, intent, recover=True
            )
        if work.step.kind == "verify":
            return Temporary(self, work).recover(intent)
        if work.step.kind == "convert":
            return self.native.run(work, intent, recover=True)
        return self.native.images.recover(work, intent)
