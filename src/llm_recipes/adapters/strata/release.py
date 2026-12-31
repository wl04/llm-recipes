"""Reviewed Strata build inputs and interface-1 staging."""

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.application.runtimes.bundles import MANIFEST, Bundle, Input, parse_manifest
from llm_recipes.domain.contracts import Problem, Reason, canonical

_BASE = (
    "rocm/dev-ubuntu-24.04@sha256:21801c0ba1bc4aba31f81ab11fe576c43daa7f2c7f42bac7baaa4d2f75273f86"
)
_FEATURES = ("gguf", "cpu-vision", "mtp")
_PLATFORM = "linux/amd64"
_COMPATIBILITY = "strata-hip-gfx1201-v1"
_ORIGINAL_DOCKERFILE = "d09a812b903de93b7b344973e480520d643f7166ecb95e2877b578f86679f1e7"
_PINS = {
    "build-requirements.lock": "fa930e4e948f12e9ae08d1f5a3fdf59f0aad3512339c6eecffc25b91f50c7f7a",
    "requirements.lock": "543f28e21d1e745c8e9c1cb3234c8569fd6e454728500fdfb18e05e751f63aac",
}
_ROLES = {
    "Dockerfile": "build",
    "versions.lock.json": "lock",
    "build-requirements.lock": "lock",
    "requirements.lock": "lock",
    "fetch_sources.py": "context",
    "check_hip.cpp": "context",
    "commands.py": "helper",
    "start": "helper",
    "convert": "helper",
}


@dataclass(frozen=True, slots=True)
class _ReleasePins:
    lock: str
    fetcher: str
    source_revision: str
    dockerfiles: tuple[str, ...]


_RELEASES = {
    "v0.2.28": _ReleasePins(
        "2e6275768d29e1635b71bb49ae13a12d649d89f81d0a87f45d0b38df0be9fa9e",
        "6cd6d5a654300b8e6086fd56175ec63d72d56252264aec2916a375a75f6ad6ac",
        "e654c31512de7dce66cd767c210ffb28d8e26fb9",
        (_ORIGINAL_DOCKERFILE,),
    ),
    "v0.2.33": _ReleasePins(
        "06af7b1f7d97815caa60c808332d5b1d848a5fa15cbcc00a9cade2f2329c4415",
        "69f578a86329ffcbde37c43d2db94d4621006581e72b2d3c1411d428eba4bf4f",
        "4f07a6b1821ddb9f367ed113d68341d7761b1ceb",
        (
            _ORIGINAL_DOCKERFILE,
            "2ff54920039c7c2741594ec07195a070e9dc44ea0fea6e24ae05bde7f5e53322",
        ),
    ),
}


def _network(revision: str) -> tuple[str, ...]:
    return (
        "https://archive.ubuntu.com/ubuntu noble,noble-updates main,universe",
        "https://security.ubuntu.com/ubuntu noble-security main,universe",
        "https://pypi.org/simple",
        "https://files.pythonhosted.org",
        f"https://codeload.github.com/Niko1221/Strata/tar.gz/{revision}",
        "https://codeload.github.com/ggml-org/llama.cpp/tar.gz/3cf03257f219afbe7334045ff7c6a06ac68c627d",
    )


@dataclass(frozen=True, slots=True)
class Build:
    """Build inputs exclude the separately reviewed registry base and model acquisition."""

    recipe: str = "Dockerfile"
    network: tuple[str, ...] = _network(_RELEASES["v0.2.28"].source_revision)
    size: int | None = None
    scratch: int | None = None


def _mode(name: str) -> int:
    return 0o755 if name in {"start", "convert"} else 0o644


def build(bundle: Bundle) -> Build:
    """Check a materializer-verified snapshot before planning or executing any step."""
    release = _RELEASES.get(bundle.release)
    if (
        release is None
        or bundle.family != "strata"
        or bundle.architecture != "gfx1201"
        or bundle.platform != _PLATFORM
        or bundle.features != _FEATURES
        or bundle.compatibility != _COMPATIBILITY
        or bundle.bases != (_BASE,)
        or len(bundle.files) != len(_ROLES)
        or {item.path: item.role for item in bundle.files} != _ROLES
    ):
        raise Problem(Reason.UNSUPPORTED, "Expected a reviewed Strata gfx1201 bundle")
    pins = {**_PINS, "versions.lock.json": release.lock, "fetch_sources.py": release.fetcher}
    for item in bundle.files:
        if (
            item.mode != _mode(item.path)
            or not 0 < item.size <= 1 << 20
            or (item.path == "Dockerfile" and item.sha256 not in release.dockerfiles)
            or item.sha256 != pins.get(item.path, item.sha256)
        ):
            raise Problem(Reason.CHANGED, "Unexpected Strata release input", item.path)
    return Build(network=_network(release.source_revision))


def _read(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem(Reason.INVALID, "Expected a regular Strata release input", path.name)
        return stream.read((1 << 20) + 1)


def _stage(source: Path, target: Path) -> Bundle:
    if source.resolve(strict=True) != source or target.resolve(strict=True) != target:
        raise Problem(Reason.INVALID, "Stage Strata using physical directories")
    if any(target.iterdir()):
        raise Problem(Reason.CONFLICT, "Expected an empty Strata staging directory")
    contents = {name: _read(source / name) for name in _ROLES}
    files = {
        name: Input(name, _ROLES[name], _mode(name), len(raw), hashlib.sha256(raw).hexdigest())
        for name, raw in contents.items()
    }
    lock = files["versions.lock.json"].sha256
    version = next((version for version, pins in _RELEASES.items() if pins.lock == lock), None)
    if version is None:
        raise Problem(Reason.CHANGED, "Unrecognized Strata source lock", "versions.lock.json")
    manifest = canonical(
        {
            "schema": 1,
            "interface": 1,
            "family": "strata",
            "release": version,
            "platform": _PLATFORM,
            "architecture": "gfx1201",
            "features": _FEATURES,
            "compatibility": _COMPATIBILITY,
            "bases": [_BASE],
            "files": [asdict(item) for item in files.values()],
        }
    ).encode()
    bundle = parse_manifest(target, manifest, hashlib.sha256(manifest).hexdigest(), _PLATFORM)
    build(bundle)
    contents[MANIFEST] = manifest
    for name, raw in contents.items():
        with (target / name).open("xb") as stream:
            stream.write(raw)
            os.fchmod(stream.fileno(), _mode(name))
    return bundle


def stage(source: Path, target: Path) -> Bundle:
    """Copy only declared release inputs from a trusted folder to an empty private directory."""
    try:
        return _stage(source.absolute(), target.absolute())
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing Strata staging directory or release input") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot stage Strata release inputs") from exc
