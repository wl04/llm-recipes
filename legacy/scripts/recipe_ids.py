"""Canonical recipe identifiers and their supported CLI aliases."""

from types import MappingProxyType

_FORMER_IDS = {
    "qwen3.8-27b-exl3": "tabbyapi-qwen3.8-27b-exl3",
    "qwen3.8-flash-next-gguf-ista-iq3-xxs": "strata-qwen3.8-flash-next-ista-iq3-xxs",
    "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs": "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs",
    "qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs": "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs",
}
LEGACY_RECIPE_IDS = MappingProxyType(
    {
        **_FORMER_IDS,
        **{
            f"{old}-rx-9070-xt-16-gb-vram": _FORMER_IDS[old]
            for old in (
                "qwen3.8-27b-exl3",
                "qwen3.8-flash-next-gguf-ista-iq3-xxs",
                "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs",
            )
        },
    }
)


def canonical_recipe_id(name: str) -> str:
    """Resolve a recipe operand, leaving unknown IDs for the caller to validate."""
    return LEGACY_RECIPE_IDS.get(name, name)
