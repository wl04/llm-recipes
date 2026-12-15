"""The reviewed Radiance v2.9.0 build and serving closure, independent of model storage."""

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.application.runtimes.bundles import MANIFEST, Bundle, Input, parse_manifest
from llm_recipes.domain.contracts import Problem, Reason, canonical

_PLATFORM = "linux/amd64"
_BASE = (
    "docker.io/stilldeadcode/radiance@sha256:"
    "e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13"
)
_FILES = (
    Input(
        "Dockerfile",
        "build",
        0o644,
        201,
        "b30b40cbd9184df13d8781470f90b1b6a20efa197ce3d66c0b67413064ae90b0",
    ),
    Input(
        "versions.lock.json",
        "lock",
        0o644,
        402,
        "0a5e8e8e0361d6412201b74a9e86e212ab8e208946c8bdcdaf63ff566912c7f1",
    ),
    Input(
        "start",
        "helper",
        0o755,
        1382,
        "44241863e680c8a70eaaa1bace9663b89256ba5bef9c47ce0099d8dbdd734c53",
    ),
)
_MANIFEST = canonical(
    {
        "schema": 1,
        "interface": 1,
        "family": "radiance",
        "release": "v2.9.0",
        "architecture": "gfx1201",
        "platform": _PLATFORM,
        "compatibility": "radiance-gfx1201-v1",
        "features": ("rad", "qwen4-35b-a3b-iq4r-v4", "text-only", "no-draft"),
        "bases": (_BASE,),
        "files": [asdict(item) for item in _FILES],
    }
).encode()
_DIGEST = hashlib.sha256(_MANIFEST).hexdigest()


@dataclass(frozen=True, slots=True)
class Build:
    """The separately reviewed base is the only external build input."""

    recipe: str = "Dockerfile"
    network: tuple[str, ...] = ()
    size: int | None = None
    scratch: int | None = None


def build(bundle: Bundle) -> Build:
    """Require the exact release snapshot verified by the bundle materializer."""
    if bundle.sha256 != _DIGEST or bundle.files != _FILES:
        raise Problem(Reason.CHANGED, "Radiance v2.9.0 build or serving inputs changed")
    if bundle != parse_manifest(bundle.source, _MANIFEST, _DIGEST, _PLATFORM):
        raise Problem(Reason.UNSUPPORTED, "Expected the pinned Radiance v2.9.0 gfx1201 release")
    return Build()


def _read(source: Path, item: Input) -> bytes:
    fd = os.open(source / item.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem(Reason.INVALID, "Expected a regular Radiance release input", item.path)
        raw = stream.read(item.size + 1)
    if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
        raise Problem(Reason.CHANGED, "Modified Radiance release input", item.path)
    return raw


def stage(source: Path, target: Path) -> Bundle:
    """Seal reviewed inputs from a trusted source in an empty private directory."""
    source, target = source.absolute(), target.absolute()
    try:
        if source.resolve(strict=True) != source or target.resolve(strict=True) != target:
            raise Problem(Reason.INVALID, "Stage Radiance using physical directories")
        if any(target.iterdir()):
            raise Problem(Reason.CONFLICT, "Expected an empty Radiance staging directory")
        bundle = parse_manifest(target, _MANIFEST, _DIGEST, _PLATFORM)
        contents = [(item.path, item.mode, _read(source, item)) for item in _FILES]
        for name, mode, raw in [*contents, (MANIFEST, 0o644, _MANIFEST)]:
            with (target / name).open("xb") as output:
                output.write(raw)
                os.fchmod(output.fileno(), mode)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing Radiance staging directory or input") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot stage Radiance release inputs") from exc
    return bundle
