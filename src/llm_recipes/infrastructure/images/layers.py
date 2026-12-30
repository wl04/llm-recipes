"""Compressed layer sizes from digest-verified linux/amd64 Docker Hub manifests."""

from collections.abc import Callable
from dataclasses import dataclass

from llm_recipes.application.runtimes.download import Download


@dataclass(frozen=True, slots=True)
class _Image:
    config: str
    size: int


_RADIANCE = (
    "docker.io/stilldeadcode/radiance@sha256:"
    "50b818f14d8e54b01948386863575f2a17ca12cd9d0cc19d6ed13c1cdc3f5a85"
)
_DEV = (
    "rocm/dev-ubuntu-24.04@sha256:21801c0ba1bc4aba31f81ab11fe576c43daa7f2c7f42bac7baaa4d2f75273f86"
)
_PYTORCH = "rocm/pytorch@sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1"
_IMAGES = {
    _RADIANCE: _Image(
        "sha256:da1781935ef1a6048f8710321ba596dc94ce79cf7c0f58f6266b0c3668fffd1f", 460_016_955
    ),
    _DEV: _Image(
        "sha256:86150958395b43592b22ff5f9b765cc5079ebfa67e81b4a62f0e4078704ada5e", 9_458_617_209
    ),
    _PYTORCH: _Image(
        "sha256:ba831047651b53d2f2b3b014447979f176252fbf48ab2541e7ee831ade550c8f", 12_518_961_170
    ),
}
# Only overlap: sha256:26538842dfbfed820e62531e047bc6cfd3359a7e0a52f59c1a951ccc6ca787fe.
_ROCM_BASES = frozenset({_DEV, _PYTORCH})
_SHARED_BYTES = 29_793_223


def estimate(
    pulls: tuple[str, ...], platform: str, cached: Callable[[str], str | None]
) -> Download | None:
    """Estimate missing bases, crediting only verified images on the same engine."""
    if not pulls:
        return Download(0, 0)
    requested = frozenset(pulls)
    if platform != "linux/amd64" or not requested <= _IMAGES.keys():
        return None

    full = sum(_IMAGES[reference].size for reference in requested)
    if requested >= _ROCM_BASES:
        full -= _SHARED_BYTES
    elif requested & _ROCM_BASES:
        (other,) = _ROCM_BASES - requested
        if cached(other) == _IMAGES[other].config:
            return Download(full, full - _SHARED_BYTES)
    return Download(full, full)
