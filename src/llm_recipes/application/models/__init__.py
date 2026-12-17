"""Verified model observations. A content hash is not an ownership receipt."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from llm_recipes.domain.contracts import Options, digest

TOKENIZER_FILES = frozenset(
    {
        "tokenizer.json",
        "tokenizer_config.json",
        "tokenizer.model",
        "special_tokens_map.json",
        "chat_template.jinja",
        "vocab.json",
        "merges.txt",
    }
)
SAFETENSORS_SIDECARS = TOKENIZER_FILES | {
    "config.json",
    "quantization_config.json",
    "generation_config.json",
    "model.safetensors.index.json",
}


def safetensors_shard_prefix(names: set[str]) -> str | None:
    """Find the numbered shard family, if any."""
    for name in sorted(names):
        if split := re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.safetensors", name):
            return split[1]
    return None


def safetensors_shards_complete(names: set[str], prefix: str) -> bool:
    return names == {
        f"{prefix}-{i:05}-of-{len(names):05}.safetensors" for i in range(1, len(names) + 1)
    }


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
