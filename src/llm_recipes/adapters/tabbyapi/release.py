"""Reviewed TabbyAPI and ExLlamaV3 build and helper inventories."""

from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.adapters._sealed import reviewed_manifest, stage_reviewed
from llm_recipes.application.runtimes.bundles import Bundle, Input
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
_REVISIONS = {
    "v1.7.4": "813d9d3f13379770e260b9178a465fcb75ddf6fc",
    "v1.6.7": "8c593e4e5c88da76a4aaf8f1b1838bb7c1fce4e0",
}


def _manifest(version: str, *changes: Input) -> bytes:
    by_path = {item.path: item for item in changes}
    return canonical(
        {
            "schema": 1,
            "interface": 1,
            "family": "tabbyapi",
            "release": version,
            "architecture": "gfx1201",
            "platform": _PLATFORM,
            "features": ("exllamav3", "exl3", "draft"),
            "compatibility": "tabbyapi-exllamav3-gfx1201-v1",
            "bases": [
                "rocm/pytorch@sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1"
            ],
            "files": [asdict(by_path.get(item.path, item)) for item in _FILES],
        }
    ).encode()


_MANIFESTS = {
    "v1.7.4": _manifest(
        "v1.7.4",
        Input(
            "Dockerfile",
            "build",
            0o644,
            1034,
            "aa30e7daa17cdabf65ec6687303cf717beb98635049645e3375a0fba96acd309",
        ),
        Input(
            "versions.lock.json",
            "lock",
            0o644,
            775,
            "ea623d769837fd308719cffee9b48121859d33bd12e1daacc7b3e3f211074f78",
        ),
    ),
    "v1.6.7": _manifest("v1.6.7"),
}


def _network(revision: str) -> tuple[str, ...]:
    return (
        "https://pypi.org/simple",
        "https://files.pythonhosted.org",
        "https://codeload.github.com/theroyallab/tabbyAPI/tar.gz/8f92fac5d9307bf1e09668c3715b32ff46ad0333",
        f"https://codeload.github.com/turboderp-org/exllamav3/tar.gz/{revision}",
    )


@dataclass(frozen=True, slots=True)
class Build:
    recipe: str = "Dockerfile"
    network: tuple[str, ...] = _network(_REVISIONS["v1.6.7"])
    size: int | None = None
    scratch: int | None = None


def build(bundle: Bundle) -> Build:
    """Only accept an exact release snapshot verified by the shared materializer."""
    manifest = _MANIFESTS.get(bundle.release)
    if manifest is None or bundle != reviewed_manifest(bundle.source, manifest, _PLATFORM):
        raise Problem(Reason.UNSUPPORTED, "Expected a reviewed TabbyAPI gfx1201 bundle")
    return Build(network=_network(_REVISIONS[bundle.release]))


def stage(source: Path, target: Path) -> Bundle:
    """Stage a separately distributable interface-1 bundle in an empty private folder."""
    return stage_reviewed(
        source, target, name="TabbyAPI", platform=_PLATFORM, manifests=_MANIFESTS.values()
    )
