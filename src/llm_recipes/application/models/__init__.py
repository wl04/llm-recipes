"""Verified model observations. A content hash is not an ownership receipt."""

from dataclasses import dataclass

from llm_recipes.domain.contracts import Options


@dataclass(frozen=True, slots=True)
class ModelFile:
    name: str
    path: str
    sha256: str
    size: int
    device: int
    inode: int
    ownership: str = "external"
    changed_ns: int = 0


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
