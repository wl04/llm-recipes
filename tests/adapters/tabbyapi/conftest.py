from pathlib import Path

import pytest

from llm_recipes.adapters.tabbyapi import stage
from llm_recipes.application.contracts import GPU
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .fixture import create_model


@pytest.fixture
def inputs(tmp_path: Path) -> Inputs:
    target = tmp_path / "runtime"
    target.mkdir()
    bundle = stage(
        Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/tabbyapi", target
    )
    (variant,) = inspect_local(create_model(tmp_path / "model")).variants
    gpu = GPU("host", "0000:03:00.0", "9070", 1, "gfx1201", 16 << 30, "renderD128", (42,))
    return Inputs(variant, bundle, (gpu,))
