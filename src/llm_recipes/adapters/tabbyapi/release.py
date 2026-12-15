"""Closed TabbyAPI v1.6.7 and ExLlamaV3 ROCm build and helper inventory."""

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.application.runtimes.bundles import MANIFEST, Bundle, Input, parse_manifest
from llm_recipes.domain.contracts import Problem, Reason, canonical

_FILES = (
    Input(
        "Dockerfile",
        "build",
        0o644,
        1157,
        "ae1725a3e6f3c844e7406c3bba797ad9da4e7e76f9ab681902bd0eee74054808",
    ),
    Input(
        "requirements.lock",
        "lock",
        0o644,
        161755,
        "c93071e061ff356f0342372359975263f75e41330df92d463061bcf8adc8b6c5",
    ),
    Input(
        "versions.lock.json",
        "lock",
        0o644,
        868,
        "e9ba5cb9997d8bf5a7a3c4d0259645f5d5f83333e3f8d723ab434c18c14bc579",
    ),
    Input(
        "fetch_sources.py",
        "context",
        0o644,
        1514,
        "e7fa931f87d37dbe358456747a789ae235eecff7965a3898ad5a7001f54ae150",
    ),
    Input(
        "check_image.py",
        "context",
        0o644,
        1647,
        "2f05522b9b608979698ee95f677c38b2a5d64298b199d597379941ba900cbbfc",
    ),
    Input(
        "commands.py",
        "helper",
        0o644,
        6013,
        "de7b0964f20177b0147149f32b773a98b226bbcc946b113df1e3489404b4f74f",
    ),
    Input(
        "start",
        "helper",
        0o755,
        66,
        "7baf714db0e40b329f91fde63c5cbae9e4c53f897e2c505c0aaebaa4c1310be9",
    ),
    Input(
        "convert",
        "helper",
        0o755,
        68,
        "c68cde1753d8df356e771840be1822ae4661fc6b0c1a3dffca39410691abebf1",
    ),
)
_PLATFORM = "linux/amd64"
_MANIFEST = canonical(
    {
        "schema": 1,
        "interface": 1,
        "family": "tabbyapi",
        "release": "v1.6.7",
        "architecture": "gfx1201",
        "platform": _PLATFORM,
        "features": ("exllamav3", "exl3", "draft"),
        "compatibility": "tabbyapi-exllamav3-gfx1201-v1",
        "bases": [
            "rocm/pytorch@sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1"
        ],
        "files": [asdict(item) for item in _FILES],
    }
).encode()


@dataclass(frozen=True, slots=True)
class Build:
    recipe: str = "Dockerfile"
    network: tuple[str, ...] = (
        "https://pypi.org/simple",
        "https://files.pythonhosted.org",
        "https://codeload.github.com/theroyallab/tabbyAPI/tar.gz/8f92fac5d9307bf1e09668c3715b32ff46ad0333",
        "https://codeload.github.com/turboderp-org/exllamav3/tar.gz/8c593e4e5c88da76a4aaf8f1b1838bb7c1fce4e0",
    )
    size: int | None = None
    scratch: int | None = None


def _release(source: Path) -> Bundle:
    return parse_manifest(source, _MANIFEST, hashlib.sha256(_MANIFEST).hexdigest(), _PLATFORM)


def build(bundle: Bundle) -> Build:
    """Only accept the exact release snapshot verified by the shared materializer."""
    if bundle != _release(bundle.source):
        raise Problem(Reason.UNSUPPORTED, "Expected the pinned TabbyAPI v1.6.7 gfx1201 bundle")
    return Build()


def _read(source: Path, item: Input) -> bytes:
    fd = os.open(source / item.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem(Reason.INVALID, "Expected a regular TabbyAPI input", item.path)
        raw = stream.read(item.size + 1)
    if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
        raise Problem(Reason.CHANGED, "Unexpected TabbyAPI release input", item.path)
    return raw


def stage(source: Path, target: Path) -> Bundle:
    """Stage a separately distributable interface-1 bundle in an empty private folder."""
    source, target = source.absolute(), target.absolute()
    try:
        if source.resolve(strict=True) != source or target.resolve(strict=True) != target:
            raise Problem(Reason.INVALID, "Stage TabbyAPI using physical directories")
        if any(target.iterdir()):
            raise Problem(Reason.CONFLICT, "Expected an empty TabbyAPI staging directory")
        bundle = _release(target)
        contents = {item.path: (_read(source, item), item.mode) for item in _FILES}
        contents[MANIFEST] = (_MANIFEST, 0o644)
        for name, (raw, mode) in contents.items():
            with (target / name).open("xb") as stream:
                stream.write(raw)
                os.fchmod(stream.fileno(), mode)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing TabbyAPI staging directory or input") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot stage TabbyAPI release inputs") from exc
    return bundle
