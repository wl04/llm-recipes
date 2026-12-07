"""Canonical recipe identifiers and their supported CLI aliases."""

from types import MappingProxyType

LEGACY_RECIPE_IDS = MappingProxyType(
    {
        f"{name}-rx-9070-xt-16-gb-vram": name
        for name in (
            "qwen3.8-27b-exl3",
            "qwen3.8-27b-gguf",
            "qwen3.8-flash-next-gguf-ista-iq3-xxs",
            "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs",
        )
    }
)


def canonical_recipe_id(name: str) -> str:
    """Resolve a recipe operand, leaving unknown IDs for the caller to validate."""
    return LEGACY_RECIPE_IDS.get(name, name)
