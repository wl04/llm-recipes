"""Revision-checked local profiles. Saving references never authorizes execution."""

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Protocol
from uuid import uuid4

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.contracts import GPU, Setting
from llm_recipes.application.models.pins import projector_pin
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical, validate_options
from llm_recipes.domain.json_input import document, fields
from llm_recipes.domain.settings import resolve

ASSET_ROLES = frozenset({"projector", "mtp", "draft", "tokenizer", "template"})


class ProfileStore(Resources, Protocol):
    def save_profile(self, record: Resource, source: Resource | None = None) -> None: ...
    def remove_profile(self, key: str, revision: int) -> None: ...


class DeviceChanged(Problem):
    """The saved GPU no longer matches the host inventory."""


@dataclass(frozen=True, slots=True)
class Draft:
    name: str
    model: str
    release: str
    device: str
    port: int
    served_id: str
    settings: Options = ()
    assets: tuple[tuple[str, str], ...] = ()
    installation: str | None = None

    def __post_init__(self) -> None:
        validate_options(self.settings)
        validate_options(self.assets)
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise Problem(Reason.INVALID, "Use a port between 1 and 65535")
        if not isinstance(self.served_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", self.served_id
        ):
            raise Problem(
                Reason.INVALID,
                "API ID must start with a letter or digit. Use A-Z, a-z, 0-9, _, . or -.",
            )
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or self.name != self.name.strip()
            or len(self.name) > 128
            or not self.name.isprintable()
        ):
            raise Problem(Reason.INVALID, "Enter a profile name without leading or trailing spaces")
        if (
            not isinstance(self.device, str)
            or not self.device.startswith("gpu:")
            or any(role not in ASSET_ROLES for role, _ in self.assets)
        ):
            raise Problem(Reason.INVALID, "Invalid profile, service endpoint, device or asset role")
        for _, key in self.references:
            if not isinstance(key, str) or not key.strip() or not key.isprintable():
                raise Problem(Reason.INVALID, "Invalid profile reference")

    @property
    def references(self) -> tuple[tuple[str, str], ...]:
        inputs = [("model", self.model), ("release", self.release), *self.assets]
        if self.installation is not None:
            inputs.append(("installation", self.installation))
        return tuple(sorted(inputs))


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    revision: int
    draft: Draft
    effective: Options
    hardware: GPU

    def record(self) -> Resource:
        return Resource(
            self.id,
            Kind.PROFILE,
            self.draft.name,
            canonical({"schema": 1, **asdict(self)}),
            self.draft.references,
            revision=self.revision,
        )


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or not value.isprintable():
        raise Problem(Reason.INVALID, "Invalid profile text")
    return value


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise Problem(Reason.INVALID, "Invalid profile number")
    return value


def _pairs(value: object) -> Options:
    if not isinstance(value, list) or not all(
        isinstance(pair, list) and len(pair) == 2 for pair in value
    ):
        raise Problem(Reason.INVALID, "Invalid profile fields")
    result = tuple((pair[0], pair[1]) for pair in value)
    validate_options(result)
    return result


def decode(record: Resource) -> Profile:
    if record.kind != Kind.PROFILE:
        raise Problem(Reason.INVALID, "Expected a profile", record.id)
    raw = document(record.payload.encode())
    if type(raw.get("schema")) is not int or raw["schema"] != 1:
        raise Problem(Reason.UNSUPPORTED, "Unknown profile schema", record.id)
    draft = fields(raw.get("draft"), set(Draft.__dataclass_fields__), "draft")
    hardware = fields(raw.get("hardware"), set(GPU.__dataclass_fields__), "hardware")
    groups = hardware["groups"]
    if not isinstance(groups, list) or any(type(group) is not int or group < 0 for group in groups):
        raise Problem(Reason.INVALID, "Invalid device groups")
    device = GPU(
        _text(hardware["host"]),
        _text(hardware["pci"]),
        _text(hardware["device"]),
        _integer(hardware["unique_id"]),
        _text(hardware["gfx"]),
        _integer(hardware["vram_bytes"]),
        _text(hardware["render"]),
        tuple(groups),
    )
    installation = draft["installation"]
    selection = Draft(
        _text(draft["name"]),
        _text(draft["model"]),
        _text(draft["release"]),
        _text(draft["device"]),
        _integer(draft["port"]),
        _text(draft["served_id"]),
        _pairs(draft["settings"]),
        tuple((role, _text(key)) for role, key in _pairs(draft["assets"])),
        None if installation is None else _text(installation),
    )
    result = Profile(record.id, record.revision, selection, _pairs(raw.get("effective")), device)
    if result.record() != record or selection.device != device.claim:
        raise Problem(Reason.CHANGED, "Profile references or hardware changed", record.id)
    return result


@dataclass(frozen=True, slots=True)
class Profiles:
    catalog: ProfileStore
    descriptors: Callable[[str], tuple[Setting, ...]]
    devices: Callable[[], tuple[GPU, ...]]

    def get(self, key: str) -> Profile:
        return decode(self.catalog.get(key))

    def _current(self, key: str, revision: int) -> Profile:
        profile = self.get(key)
        if type(revision) is not int or profile.revision != revision:
            raise Problem(Reason.CHANGED, "Profile revision changed", key, "Refresh profiles")
        return profile

    def _resolve(self, key: str, revision: int, draft: Draft) -> Profile:
        for role, reference in draft.references:
            resource = self.catalog.get(reference)
            if role == "projector" and resource.kind == Kind.PROJECTOR_PIN:
                projector_pin(resource)
                continue
            kind = {"release": Kind.RELEASE, "installation": Kind.INSTALLATION}.get(
                role, Kind.VARIANT
            )
            if resource.kind != kind:
                raise Problem(Reason.INVALID, "Wrong resource kind for profile", role)
            if kind == Kind.INSTALLATION and ("release", draft.release) not in resource.inputs:
                raise Problem(Reason.CHANGED, "Installation belongs to a different release")
        effective = resolve(self.descriptors(draft.release), draft.settings)
        matches = [gpu for gpu in self.devices() if gpu.claim == draft.device]
        if len(matches) != 1:
            raise Problem(Reason.UNAVAILABLE, "Select one observed device", draft.device)
        return Profile(key, revision, draft, effective, matches[0])

    def preview(
        self, draft: Draft, previous: Profile | None = None, *, expected_hardware: GPU | None = None
    ) -> Profile:
        """Resolve a draft against the selected device, defaulting to the saved identity."""
        if previous is None:
            profile = self._resolve("draft", 1, draft)
        else:
            profile = self._resolve(previous.id, previous.revision + 1, draft)
            if draft.device == previous.draft.device and expected_hardware is None:
                expected_hardware = previous.hardware
        if expected_hardware is not None and profile.hardware != expected_hardware:
            raise Problem(Reason.CHANGED, "Selected device was replaced", draft.device)
        return profile

    def create(self, draft: Draft, *, expected_hardware: GPU | None = None) -> Profile:
        profile = self.preview(draft, expected_hardware=expected_hardware)
        return self._save(replace(profile, id=str(uuid4())), None)

    def edit(
        self, key: str, revision: int, draft: Draft, *, expected_hardware: GPU | None = None
    ) -> Profile:
        previous = self._current(key, revision)
        profile = self.preview(draft, previous, expected_hardware=expected_hardware)
        return self._save(profile, previous)

    def _save(self, profile: Profile, previous: Profile | None) -> Profile:
        self.catalog.save_profile(profile.record(), previous.record() if previous else None)
        return profile

    def duplicate(self, key: str, revision: int, name: str) -> Profile:
        original = self._current(key, revision)
        draft = replace(original.draft, name=name)
        copy = replace(original, id=str(uuid4()), revision=1, draft=draft)
        self.catalog.save_profile(copy.record(), original.record())
        return copy

    def remove(self, key: str, revision: int) -> None:
        self._current(key, revision)
        self.catalog.remove_profile(key, revision)
