"""Profile choices and estimates. Nothing here admits a Job or probes Docker."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Row
from llm_recipes.application.materials import Materials
from llm_recipes.application.models.pins import projector_pin
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.application.runtimes.adapters import Adapter, Asset, Plan, Select
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.domain.recommendations import Configuration, Preset, configure

from . import Draft, Profile, Profiles
from .portable import Imported, export_profile, import_profile


@dataclass(frozen=True, slots=True)
class Welcome:
    store: str
    devices: tuple[GPU, ...]
    memory: int | None
    free: int | None
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Evidence:
    """An observation for recalculation only. Preparation verifies every file afresh."""

    store: str
    model: str
    release: str
    inputs: Inputs
    roles: tuple[tuple[str, str], ...]
    assets: tuple[tuple[str, Asset], ...]


@dataclass(frozen=True, slots=True)
class Projection:
    inputs: Evidence
    plan: Plan
    preset: Configuration | None
    preparation: bool
    restart: bool
    verification: bool

    @property
    def hardware(self) -> GPU:
        (device,) = self.inputs.inputs.devices
        return device


def _asset(materials: Materials, role: str, key: str) -> Asset:
    if role == "projector":
        record = materials.models.catalog.get(key)
        if record.kind == Kind.PROJECTOR_PIN:
            return projector_pin(record)
    return materials.variant(key)


def resolve_plan(
    materials: Materials,
    profile: Profile,
    select: Select,
    memory: Callable[[], int],
    cached: Evidence | None = None,
) -> tuple[Evidence, Adapter, Plan]:
    draft = profile.draft
    store = materials.models.store
    devices = (profile.hardware,)
    if (
        cached
        and cached.store == store
        and cached.model == draft.model
        and cached.release == draft.release
        and cached.inputs.devices == devices
    ):
        inputs = cached.inputs
    else:
        inputs = materials.inputs(draft.model, draft.release, devices)
        cached = None
    adapter = select(inputs.bundle)
    assets = dict(draft.assets)
    if assets.keys() - dict(adapter.assets).keys():
        raise Problem(Reason.UNSUPPORTED, "Unexpected assets for selected runtime")
    roles = tuple(
        (role, assets[role])
        for role, setting in adapter.assets
        if dict(profile.effective).get(setting) and role in assets
    )
    variants = (
        cached.assets
        if cached and cached.roles == roles
        else tuple((role, _asset(materials, role, key)) for role, key in roles)
    )
    evidence = Evidence(store, draft.model, draft.release, inputs, roles, variants)
    plan = adapter.resolve(
        inputs,
        draft.settings,
        {"pack": inputs.variant, **dict(variants)},
        memory(),
        draft.served_id,
    )
    if plan.model_id != draft.served_id:
        raise Problem(Reason.CHANGED, "Different model identifier selected")
    if canonical(plan.assessment.configuration.effective) != canonical(profile.effective):
        raise Problem(Reason.CHANGED, "Effective settings changed; review profile")
    return evidence, adapter, plan


def _compact(adapter: Adapter, draft: Draft, plan: Plan) -> Configuration | None:
    context = next((s for s in adapter.settings if s.key == "context"), None)
    if not context or type(context.default) is not int or context.default <= 2048:
        return None
    target = plan.assessment.selection
    preset = Preset("Compact", target, (("context", 2048),), "Compact / shorter context")
    return configure(adapter.settings, draft.settings, target, supported=(preset,), selected=preset)


@dataclass(frozen=True, slots=True)
class ProfileWorkspace:
    profiles: Profiles
    materials: Materials
    adapter: Select
    memory: Callable[[], int]
    welcome: Callable[[], Welcome | None]
    read_file: Callable[[Path], bytes]
    write_file: Callable[[Path, bytes], None]
    device_info: Callable[[], Welcome]
    inspect_file: Callable[[Path], str | None] | None = None
    replace_file: Callable[[Path, bytes, str], None] | None = None

    def load(self, path: Path) -> Imported:
        return import_profile(self.profiles, self.read_file(path))

    def export(self, key: str, revision: int | None, path: Path) -> None:
        self.write_file(path, export_profile(self.profiles, key, revision))

    def destination(self, path: Path) -> str | None:
        """Return an opaque proof for confirmation, or None only for a missing file."""
        if self.inspect_file is None:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect export destination")
        return self.inspect_file(path)

    def replace_export(self, key: str, revision: int, path: Path, proof: str) -> None:
        """Replace only the reviewed document with the selected profile revision."""
        if self.replace_file is None:
            raise Problem(Reason.UNAVAILABLE, "Cannot replace profile export")
        if type(revision) is not int or not proof:
            raise Problem(Reason.CHANGED, "Review profile and destination before replacing")
        self.replace_file(path, export_profile(self.profiles, key, revision), proof)

    def device_choices(self) -> tuple[tuple[Row, GPU], ...]:
        return tuple(
            (Row(g.claim, str(g.unique_id), g.gfx, g.pci, f"{g.vram_bytes} B VRAM"), g)
            for g in self.profiles.devices()
        )

    def choices(self, role: str) -> tuple[Row, ...]:
        if role == "device":
            return tuple(row for row, _ in self.device_choices())
        kind = Kind.RELEASE if role == "release" else Kind.VARIANT
        rows = []
        for item in self.profiles.catalog.list(kind):
            fields = document(item.payload.encode())
            if kind == Kind.RELEASE:
                label = f"{fields.get('family', '?')} {item.label}"
                summary = f"{fields.get('architecture', '?')} / {fields.get('sha256', '?')}"
            else:
                label = item.label
                architecture = fields.get("architecture") or "unknown"
                summary = f"{fields.get('format', '?')} / {architecture} / {len(item.inputs)} files"
            rows.append(Row(item.id, str(item.revision), label, "Fit not checked", summary))
        if role == "projector":
            for item in self.profiles.catalog.list(Kind.PROJECTOR_PIN):
                pin = projector_pin(item)
                summary = f"{pin.size} B / {pin.sha256} / {pin.url}"
                rows.append(Row(item.id, item.fingerprint, pin.name, "Pinned download", summary))
        return tuple(rows)

    def inspect(
        self,
        draft: Draft,
        previous: Profile | None = None,
        *,
        cached: Evidence | None = None,
        expected_hardware: GPU | None = None,
    ) -> Projection:
        profile = self.profiles.preview(draft, previous, expected_hardware=expected_hardware)
        evidence, adapter, plan = resolve_plan(
            self.materials, profile, self.adapter, self.memory, cached
        )
        preparation = restart = True
        if previous:
            old = previous.draft
            hardware_changed = previous.hardware != profile.hardware
            restart = (
                hardware_changed
                or replace(old, name=draft.name, settings=()) != replace(draft, settings=())
                or previous.effective != profile.effective
            )
            preparation = old.references != draft.references or hardware_changed
            if not preparation and previous.effective != profile.effective:
                before, after = dict(previous.effective), dict(profile.effective)
                preparation = any(
                    set(setting.effects) - {"capacity", "restart", "verification"}
                    for setting in adapter.settings
                    if before.get(setting.key) != after.get(setting.key)
                )
        return Projection(
            evidence, plan, _compact(adapter, draft, plan), preparation, restart, restart
        )
