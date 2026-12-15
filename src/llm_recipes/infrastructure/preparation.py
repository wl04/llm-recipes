"""Resolve a saved selection into the shared preparation graph and exact launch inputs."""

from dataclasses import asdict, dataclass, replace
from typing import Protocol

from llm_recipes.adapters.strata import Plan
from llm_recipes.application.contracts import Request
from llm_recipes.application.models import Variant
from llm_recipes.application.preparation import Target, verification_targets
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.application.profiles import Profile, Profiles
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.preparation import Need, Output, State, Work, ordered
from llm_recipes.infrastructure.docker.policy import Engine
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.storage.native import Native
from llm_recipes.infrastructure.temporary import Temporary, verification_step


class Resolve(Protocol):
    def __call__(
        self,
        inputs: Inputs,
        overrides: Options,
        *,
        projector: Variant | None,
        mtp: Variant | None,
        host_bytes: int | None,
        served_id: str,
    ) -> Plan: ...


@dataclass(frozen=True)
class Selected:
    profile: Profile
    inputs: Inputs
    engine: Engine
    plan: Plan
    target: Target
    installation: str
    conversions: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Preparation:
    profiles: Profiles
    host: LinuxHost
    native: Native
    adapter: Resolve
    verifier: Verifier

    def select(self, key: str) -> Selected:
        profile = self.profiles.get(key)
        draft = profile.draft
        images = self.native.images
        materials = images.materials
        devices = tuple(d for d in self.host.gpus() if d.claim == draft.device)
        if devices != (profile.hardware,):
            raise Problem(Reason.CHANGED, "Review the selected GPU again")
        inputs = materials.inputs(draft.model, draft.release, devices)
        assets = dict(draft.assets)
        if assets.keys() - {"projector", "mtp"}:
            raise Problem(Reason.UNSUPPORTED, "Unexpected assets for selected runtime")
        variants = {"pack": inputs.variant}
        ids = {"pack": draft.model, **assets}
        for setting, role in (("vision", "projector"), ("mtp", "mtp")):
            if dict(profile.effective).get(setting) and role in assets:
                variants[role] = materials.variant(assets[role])
        plan = self.adapter(
            inputs,
            draft.settings,
            projector=variants.get("projector"),
            mtp=variants.get("mtp"),
            host_bytes=self.host.memory(),
            served_id=draft.served_id,
        )
        if canonical(plan.assessment.configuration.effective) != canonical(profile.effective):
            raise Problem(Reason.CHANGED, "Effective settings changed; review profile")
        engine = images.docker.access()
        runtime = images.target(draft.release, inputs.bundle, engine)
        installation = runtime.needs[-1].key
        if draft.installation is not None:
            if draft.installation != installation:
                raise Problem(Reason.CHANGED, "Different runtime installation selected")
            images.installation(installation, engine)
        needs = list(runtime.needs)
        conversions = []
        for conversion in plan.conversions:
            role = conversion.role
            source = ids[role]
            variant = variants[role]
            if conversion.files != variant.files:
                raise Problem(Reason.CHANGED, "Conversion inputs differ from selection")
            needs.append(
                Need(
                    "model" if role == "pack" else role,
                    source,
                    State.VERIFIED,
                    proof=digest(asdict(variant)),
                )
            )
            slot = digest(("conversion", installation, source, conversion.key))
            step = Step(
                "convert",
                slot,
                (
                    ("engine", canonical(asdict(engine))),
                    ("bundle", inputs.bundle.sha256),
                    ("release_id", draft.release),
                    ("role", role),
                    ("conversion", conversion.key),
                    ("compat_bf16", dict(conversion.settings).get("compat_bf16")),
                    ("argv", canonical(conversion.argv)),
                    ("outputs", canonical(conversion.outputs)),
                    ("inputs", canonical([f.name for f in conversion.files])),
                ),
                (source, installation),
                size=conversion.size,
                access=("docker", "network-none"),
                allow_reuse=True,
            )
            needs.append(Need("conversion", slot, State.REQUIRED, step, scratch=conversion.scratch))
            conversions.append((role, slot))
        for role in ("projector", "mtp"):
            if role not in variants:
                needs.append(Need(role, "disabled:" + role, State.DISABLED))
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
        return Selected(
            profile,
            inputs,
            engine,
            plan,
            plan.assessment.apply(target),
            installation,
            tuple(conversions),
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
            needs.append(Need("verification", step.target, State.REQUIRED, step))
        return replace(base.target, needs=ordered(tuple(needs)))

    def inspect(self, work: Work) -> Output | None:
        if work.step.kind == "verify":
            return Temporary(self, work).inspect()
        if work.step.kind == "convert":
            return self.native.inspect(work)
        return self.native.images.inspect(work)

    def execute(self, work: Work, intent: str) -> Output:
        if work.step.kind == "verify":
            return Temporary(self, work).execute(intent=intent)
        if work.step.kind == "convert":
            return self.native.run(work, intent)
        return self.native.images.execute(work=work, intent=intent)

    def recover(self, work: Work, intent: str) -> Output:
        if work.step.kind == "verify":
            return Temporary(self, work).recover(intent)
        if work.step.kind == "convert":
            return self.native.run(work, intent, recover=True)
        return self.native.images.recover(work, intent)
