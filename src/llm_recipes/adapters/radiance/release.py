"""Reviewed Radiance build and serving closures, independent of model storage."""

from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.adapters._sealed import reviewed_manifest, stage_reviewed
from llm_recipes.application.runtimes.bundles import Bundle, Input
from llm_recipes.domain.contracts import Problem, Reason, canonical

_PLATFORM = "linux/amd64"
_IMAGE = "docker.io/stilldeadcode/radiance@sha256:"
_START = Input(
    "start",
    "helper",
    0o755,
    1382,
    "44241863e680c8a70eaaa1bace9663b89256ba5bef9c47ce0099d8dbdd734c53",
)


def _manifest(version: str, base: str, recipe: str, lock: str, lock_size: int) -> bytes:
    files = (
        Input("Dockerfile", "build", 0o644, 201, recipe),
        Input("versions.lock.json", "lock", 0o644, lock_size, lock),
        _START,
    )
    return canonical(
        {
            "schema": 1,
            "interface": 1,
            "family": "radiance",
            "release": version,
            "architecture": "gfx1201",
            "platform": _PLATFORM,
            "compatibility": "radiance-gfx1201-v1",
            "features": ("rad", "qwen4-35b-a3b-iq4r-v4", "text-only", "no-draft"),
            "bases": (_IMAGE + base,),
            "files": [asdict(item) for item in files],
        }
    ).encode()


_MANIFESTS = {
    "v2.10.1": _manifest(
        "v2.10.1",
        "50b818f14d8e54b01948386863575f2a17ca12cd9d0cc19d6ed13c1cdc3f5a85",
        "40553948a06d0e612b61c88d4329a64c1ce97790c819c540076b7f7368f22344",
        "05b2d33e82e558b1129f38d9aef209b3668ce9772857c6bfde6e85f32cd08a2a",
        404,
    ),
    "v2.9.0": _manifest(
        "v2.9.0",
        "e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13",
        "b30b40cbd9184df13d8781470f90b1b6a20efa197ce3d66c0b67413064ae90b0",
        "0a5e8e8e0361d6412201b74a9e86e212ab8e208946c8bdcdaf63ff566912c7f1",
        402,
    ),
}


@dataclass(frozen=True, slots=True)
class Build:
    """The separately reviewed base is the only external build input."""

    recipe: str = "Dockerfile"
    network: tuple[str, ...] = ()
    size: int | None = None
    scratch: int | None = None


def build(bundle: Bundle) -> Build:
    """Require the exact release snapshot verified by the bundle materializer."""
    manifest = _MANIFESTS.get(bundle.release)
    if manifest is None:
        raise Problem(Reason.UNSUPPORTED, "Expected a reviewed Radiance gfx1201 release")
    expected = reviewed_manifest(bundle.source, manifest, _PLATFORM)
    if bundle.sha256 != expected.sha256 or bundle.files != expected.files:
        raise Problem(Reason.CHANGED, "Radiance build or serving inputs changed")
    if bundle != expected:
        raise Problem(Reason.UNSUPPORTED, "Expected a reviewed Radiance gfx1201 release")
    return Build()


def stage(source: Path, target: Path) -> Bundle:
    """Seal reviewed inputs from a trusted source in an empty private directory."""
    return stage_reviewed(
        source, target, name="Radiance", platform=_PLATFORM, manifests=_MANIFESTS.values()
    )
