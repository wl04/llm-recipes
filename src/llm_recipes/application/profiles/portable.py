"""Resolve portable requirements to draft references without acquiring or saving anything."""

import re
from dataclasses import dataclass

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.contracts import GPU
from llm_recipes.application.models.pins import projector_pin
from llm_recipes.application.runtimes.bundles import check_sha256
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical
from llm_recipes.domain.json_input import document, fields, positive_integer
from llm_recipes.domain.settings import resolve

from . import ASSET_ROLES, Draft, Profiles

_KEYS = {"schema", "name", "port", "served_id", "settings", "assets", "runtime", "hardware"}
_NUMBERS = {
    "context",
    "cache_bits",
    "draft_bits",
    "slots",
    "concurrency",
    "output_limit",
    "resident_experts",
}
_FLAGS = {"vision", "mtp", "draft", "compat_bf16"}


@dataclass(frozen=True, slots=True)
class Imported:
    draft: Draft | None
    blockers: tuple[str, ...]
    requirements: str
    matches: tuple[tuple[str, str], ...] = ()
    hardware: GPU | None = None

    @property
    def device_revision(self) -> str:
        return str(self.hardware.unique_id) if self.hardware else ""


def _settings(raw: object) -> Options:
    if not isinstance(raw, dict):
        raise Problem(Reason.INVALID, "Expected portable settings")
    for key, value in raw.items():
        if not (
            (key in _NUMBERS and type(value) is int and 0 <= value < 2**63)
            or (key in _FLAGS and type(value) is bool)
        ):
            raise Problem(Reason.INVALID, "Setting is not portable")
    return tuple(sorted(raw.items()))


def _label(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w][\w. +@-]{0,127}", value):
        raise Problem(Reason.INVALID, "Invalid portable label")
    return value


def _runtime(record: Resource) -> dict[str, str]:
    raw = document(record.payload.encode())
    return {
        "family": _label(raw.get("family")),
        "release": _label(raw.get("release")),
        "sha256": check_sha256(raw.get("sha256")),
    }


def _files(catalog: Resources, variant: Resource) -> list[dict[str, object]] | None:
    if variant.kind == Kind.PROJECTOR_PIN:
        pin = projector_pin(variant)
        return [{"sha256": pin.sha256, "size": pin.size}]
    files: list[dict[str, object]] = []
    for _, key in variant.inputs:
        record = catalog.get(key)
        if record.kind != Kind.ARTIFACT:
            raise Problem(Reason.INVALID, "Invalid model artifact")
        raw = document(record.payload.encode())
        if raw.get("sha256") == "":
            return None
        files.append(
            {
                "sha256": check_sha256(raw.get("sha256")),
                "size": positive_integer(raw.get("size"), "size"),
            }
        )
    return sorted(files, key=canonical)


def export_profile(profiles: Profiles, key: str, revision: int | None = None) -> bytes:
    profile = profiles.get(key)
    if revision is not None and profile.revision != revision:
        raise Problem(Reason.CHANGED, "Profile changed before export")
    draft = profile.draft
    catalog = profiles.catalog
    assets = {
        role: _files(catalog, catalog.get(reference))
        for role, reference in draft.references
        if role == "model" or role in ASSET_ROLES
    }
    if any(files is None for files in assets.values()):
        raise Problem(Reason.UNSUPPORTED, "Portable profiles require checksum-pinned model files")
    if not all(assets.values()):
        raise Problem(Reason.MISSING, "Cannot export incomplete model references")
    raw = canonical(
        {
            "schema": 1,
            "name": _label(draft.name),
            "port": draft.port,
            "served_id": draft.served_id,
            "assets": assets,
            "runtime": _runtime(catalog.get(draft.release)),
            "hardware": {"gfx": _label(profile.hardware.gfx), "vram": profile.hardware.vram_bytes},
            "settings": dict(_settings(dict(profile.effective))),
        }
    ).encode()
    document(raw)
    return raw


def _assets(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or "model" not in raw or raw.keys() - ASSET_ROLES - {"model"}:
        raise Problem(Reason.INVALID, "Expected portable model roles")
    result = {}
    for role, files in raw.items():
        if not isinstance(files, list) or not 1 <= len(files) <= 4096:
            raise Problem(Reason.INVALID, "Invalid artifact list")
        for entry in files:
            item = fields(entry, {"sha256", "size"}, "artifact")
            check_sha256(item["sha256"])
            positive_integer(item["size"], "size")
        result[role] = canonical(sorted(files, key=canonical))
    return result


@dataclass(frozen=True, slots=True)
class PortableProfile:
    name: str
    port: int
    served_id: str
    settings: Options
    assets: tuple[tuple[str, str], ...]
    runtime: str
    gfx: str
    vram: int
    requirements: str


def parse_portable(content: bytes) -> PortableProfile:
    """Validate the complete portable document without resolving local resources."""
    raw = fields(document(content), _KEYS, "profile")
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        raise Problem(Reason.UNSUPPORTED, "Unknown portable profile schema")
    name = _label(raw["name"])
    port = positive_integer(raw["port"], "port")
    served = _label(raw["served_id"])
    if port > 65535 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", served):
        raise Problem(Reason.INVALID, "Invalid portable endpoint")
    settings = _settings(raw["settings"])
    requirements = _assets(raw["assets"])
    runtime = fields(raw["runtime"], {"family", "release", "sha256"}, "runtime")
    _label(runtime["family"])
    _label(runtime["release"])
    check_sha256(runtime["sha256"])
    hardware = fields(raw["hardware"], {"gfx", "vram"}, "hardware")
    gfx = _label(hardware["gfx"])
    vram = positive_integer(hardware["vram"], "vram")
    return PortableProfile(
        name,
        port,
        served,
        settings,
        tuple(requirements.items()),
        canonical(runtime),
        gfx,
        vram,
        canonical(raw),
    )


def import_profile(profiles: Profiles, content: bytes) -> Imported:
    portable = parse_portable(content)
    catalog = profiles.catalog
    blockers: list[str] = []
    if any(r.label.casefold() == portable.name.casefold() for r in catalog.list(Kind.PROFILE)):
        blockers.append("Profile name in use")
    variants: dict[str, list[str]] = {}
    for record in catalog.list(Kind.VARIANT):
        if files := _files(catalog, record):
            variants.setdefault(canonical(files), []).append(record.id)
    local = {}
    for role, pins in portable.assets:
        matches = variants.get(pins, [])
        if len(matches) == 1:
            local[role] = matches[0]
        else:
            blockers.append(f"Ambiguous {role}" if matches else f"Missing {role}")
    releases = [
        r.id for r in catalog.list(Kind.RELEASE) if canonical(_runtime(r)) == portable.runtime
    ]
    if len(releases) != 1:
        blockers.append("Ambiguous runtime" if releases else "Missing runtime")
    else:
        try:
            if resolve(profiles.descriptors(releases[0]), portable.settings) != portable.settings:
                blockers.append("Incomplete settings")
        except Problem:
            blockers.append("Incompatible runtime settings")
    try:
        observed = profiles.devices()
    except Problem as error:
        if error.reason not in (
            Reason.DENIED,
            Reason.UNAVAILABLE,
            Reason.UNSUPPORTED,
            Reason.MISSING,
        ):
            raise
        blockers.append(f"Device inspection {error.reason}")
        devices = []
    else:
        devices = [g for g in observed if g.gfx == portable.gfx and g.vram_bytes >= portable.vram]
        if len(devices) != 1:
            blockers.append("Select one matching device" if devices else "No matching device")
    resolved = dict(local)
    if len(releases) == 1:
        resolved["release"] = releases[0]
    if len(devices) == 1:
        resolved["device"] = devices[0].claim
    draft = None
    if not blockers:
        draft = Draft(
            portable.name,
            local.pop("model"),
            releases[0],
            devices[0].claim,
            portable.port,
            portable.served_id,
            portable.settings,
            tuple(sorted(local.items())),
        )
    return Imported(
        draft,
        tuple(blockers),
        portable.requirements,
        tuple(sorted(resolved.items())),
        devices[0] if len(devices) == 1 else None,
    )
