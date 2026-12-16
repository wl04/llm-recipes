"""Verified model observations. A content hash is not an ownership receipt."""

from collections.abc import Mapping
from dataclasses import dataclass

from llm_recipes.domain.contracts import Options, digest


@dataclass(frozen=True, slots=True)
class ModelFile:
    name: str
    path: str
    sha256: str  # Empty for a local file observed without hashing its contents.
    size: int
    device: int
    inode: int
    ownership: str = "external"
    changed_ns: int = 0


def local_identity(file: Mapping[str, object]) -> str:
    """Identify a file observation, not its byte contents."""
    return "local:" + digest(
        tuple(file.get(key) for key in ("path", "device", "inode", "size", "changed_ns"))
    )


@dataclass(frozen=True, slots=True)
class Variant:
    format: str
    architecture: str | None
    quantization: tuple[str, ...]
    tensors: tuple[str, ...]
    files: tuple[ModelFile, ...]
    metadata: Options = ()


@dataclass(frozen=True, slots=True)
class Scan:
    source: str
    variants: tuple[Variant, ...]
    duplicate_bytes: int
    blockers: tuple[str, ...] = ()
