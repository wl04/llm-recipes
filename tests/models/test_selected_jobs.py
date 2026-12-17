from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState
from llm_recipes.application.models.importing import import_request
from llm_recipes.bootstrap import launcher
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf, split_gguf


@pytest.mark.parametrize("mode", ["symlink", "copy"])
def test_import_registers_split_model_when_first_shard_has_unpadded_metadata_only(
    tmp_path: Path, mode: str
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    models = app.materials(app.store.initialize()).models
    source = tmp_path / "split"
    source.mkdir()
    first, last = "model-00001-of-00002.gguf", "model-00002-of-00002.gguf"
    (source / first).write_bytes(split_gguf(0, empty_shard=0, padded=False))
    (source / last).write_bytes(
        gguf("qwen4exp", shard=1, count=2, dtype=42, elements=64, payload=18)
    )
    key = approve(app, preview(app, import_request((source,), mode)), "split")

    job = app.run_worker(key, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    if mode == "copy":
        source.rename(tmp_path / "hidden")
    (variant,) = models.catalog.list(Kind.VARIANT)
    registered = models.variant(variant.id)
    assert registered.architecture == "qwen4exp"
    assert registered.quantization == ("Q2_0",)
    assert tuple(file.name for file in registered.files) == (first, last)
