from pathlib import Path

import pytest

from llm_recipes.adapters.strata import stage
from llm_recipes.application.contracts import GPU
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .fixture import gguf


@pytest.fixture
def inputs(tmp_path: Path) -> Inputs:
    target = tmp_path / "runtime"
    target.mkdir()
    bundle = stage(
        Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/strata", target
    )
    model = tmp_path / "tiny.gguf"
    model.write_bytes(gguf())
    (variant,) = inspect_local(model).variants
    gpu = GPU("host", "0000:03:00.0", "9070", 1, "gfx1201", 16 << 30, "renderD128", (42,))
    return Inputs(variant, bundle, (gpu,))
