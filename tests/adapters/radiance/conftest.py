import hashlib
from pathlib import Path

import pytest

from llm_recipes.adapters.radiance import stage
from llm_recipes.application.contracts import GPU
from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.application.preparation.assessment import Inputs

from .fixture import create_model


@pytest.fixture
def unpinned(tmp_path: Path) -> Inputs:
    target = tmp_path / "runtime"
    target.mkdir()
    bundle = stage(
        Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/radiance", target
    )
    model = create_model(tmp_path / "tiny.rad")
    info = model.stat()
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    file = ModelFile(model.name, str(model), digest, info.st_size, info.st_dev, info.st_ino)
    variant = Variant("rad", None, (), (), (file,), ())
    gpu = GPU("host", "0000:03:00.0", "9070", 1, "gfx1201", 16 << 30, "renderD128", (42,))
    return Inputs(variant, bundle, (gpu,))


@pytest.fixture
def inputs(unpinned: Inputs, monkeypatch: pytest.MonkeyPatch) -> Inputs:
    (file,) = unpinned.variant.files
    monkeypatch.setattr("llm_recipes.adapters.radiance.adapter.MODEL_PIN", (file.size, file.sha256))
    return unpinned
