"""Interface 1: a closed inventory rooted beside the trusted manifest."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.domain.json_input import document, fields, positive_integer

MANIFEST = "manifest.json"
_TOKEN = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,127}")
_REFERENCE = re.compile(
    r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?"
    r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
)


def check_sha256(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise Problem(Reason.INVALID, "Expected a SHA256 identity")
    return value


def check_reference(value: object) -> str:
    if not isinstance(value, str) or len(value) > 512 or not _REFERENCE.fullmatch(value):
        raise Problem(Reason.INVALID, "Expected a digest-pinned registry image")
    return value


def _token(value: object) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise Problem(Reason.INVALID, "Invalid bundle identifier")
    return value


def _identifiers(value: object, *, images: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise Problem(Reason.INVALID, "Expected a list of identifiers")
    items = tuple(check_reference(item) if images else _token(item) for item in value)
    if len(set(items)) != len(items):
        raise Problem(Reason.INVALID, "Duplicate bundle identifier")
    return items


@dataclass(frozen=True, slots=True)
class Input:
    path: str
    role: str
    mode: int
    size: int
    sha256: str


def _inventory(value: object) -> tuple[Input, ...]:
    if not isinstance(value, list):
        raise Problem(Reason.INVALID, "Expected a bundle inventory")
    files = []
    names = {MANIFEST}
    directories: dict[str, str] = {}
    for entry in value:
        item = fields(entry, {"path", "role", "mode", "size", "sha256"}, "files[]")
        path = item["path"]
        if not isinstance(path, str) or len(path) > 1024 or path.count("/") >= 32:
            raise Problem(Reason.INVALID, "Invalid bundle path")
        parts = path.split("/")
        for i, part in enumerate(parts):
            _token(part)
            parent = "/".join(parts[:i])
            key = parent.lower()
            if key in names or directories.setdefault(key, parent) != parent:
                raise Problem(Reason.INVALID, "Colliding bundle paths")
        if path.lower() in directories or path.lower() in names:
            raise Problem(Reason.INVALID, "Colliding bundle paths")
        names.add(path.lower())
        role = _token(item["role"])
        mode, size = item["mode"], item["size"]
        if (
            role not in {"build", "context", "helper", "template", "lock"}
            or type(mode) is not int
            or mode not in (0o644, 0o755)
            or type(size) is not int
            or not 0 <= size < 2**63
        ):
            raise Problem(Reason.INVALID, "Invalid bundle input")
        files.append(Input(path, role, mode, size, check_sha256(item["sha256"])))
    if sum(file.role == "build" for file in files) != 1:
        raise Problem(Reason.INVALID, "Expected one build recipe")
    return tuple(files)


@dataclass(frozen=True, slots=True)
class Bundle:
    source: Path
    sha256: str
    family: str
    release: str
    platform: str
    architecture: str
    features: tuple[str, ...]
    compatibility: str
    bases: tuple[str, ...]
    files: tuple[Input, ...]
    manifest_size: int

    def review(self, store: str, offline: bool) -> Review:
        step = Step(
            "materialize-bundle",
            self.sha256,
            inputs=(
                ("source", str(self.source)),
                ("sha256", self.sha256),
                ("family", self.family),
                ("release", self.release),
                ("platform", self.platform),
                ("architecture", self.architecture),
                ("compatibility", self.compatibility),
            ),
            size=self.manifest_size + sum(item.size for item in self.files),
            allow_reuse=True,
        )
        return Review(
            store,
            "runtimes.install",
            self.sha256,
            (step,),
            claims=("bundle:" + self.sha256,),
            offline=offline,
        )


def parse_manifest(source: Path, raw: bytes, expected: str, platform: str) -> Bundle:
    if hashlib.sha256(raw).hexdigest() != check_sha256(expected):
        raise Problem(Reason.CHANGED, "Bundle manifest identity mismatch", expected)
    keys = {
        "schema",
        "interface",
        "family",
        "release",
        "platform",
        "architecture",
        "features",
        "compatibility",
        "bases",
        "files",
    }
    data = fields(document(raw), keys, "manifest")
    if (
        positive_integer(data["schema"], "schema") != 1
        or positive_integer(data["interface"], "interface") != 1
        or data["platform"] != platform
        or not re.fullmatch(r"linux/[a-z0-9_]+", platform)
    ):
        raise Problem(Reason.UNSUPPORTED, "Incompatible bundle schema, interface or platform")
    return Bundle(
        source,
        expected,
        _token(data["family"]),
        _token(data["release"]),
        platform,
        _token(data["architecture"]),
        _identifiers(data["features"]),
        _token(data["compatibility"]),
        _identifiers(data["bases"], images=True),
        _inventory(data["files"]),
        len(raw),
    )
