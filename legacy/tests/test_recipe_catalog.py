"""Public catalog identifiers and historical recipe operands."""

from pathlib import Path

import pytest
from launcher import discover_recipes
from recipe_ids import canonical_recipe_id

ROOT = Path(__file__).resolve().parents[1]
RENAMED = (
    ("qwen3.8-27b-exl3", "tabbyapi-qwen3.8-27b-exl3"),
    ("qwen3.8-flash-next-gguf-ista-iq3-xxs", "strata-qwen3.8-flash-next-ista-iq3-xxs"),
    ("qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs", "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"),
    ("qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs", "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs"),
)


def test_discover_recipes_lists_only_canonical_catalog_entries() -> None:
    assert set(discover_recipes(ROOT / "recipes")) == {
        "comfyui",
        "radiance-qwen4-35b-a3b-iq4r-v4",
        *(new for _, new in RENAMED),
    }


@pytest.mark.parametrize(("old", "new"), RENAMED)
def test_canonical_recipe_id_resolves_former_catalog_operands(old: str, new: str) -> None:
    assert canonical_recipe_id(old) == new


@pytest.mark.parametrize(("old", "new"), RENAMED[:3])
def test_canonical_recipe_id_resolves_supported_hardware_operands(old: str, new: str) -> None:
    assert canonical_recipe_id(f"{old}-rx-9070-xt-16-gb-vram") == new
