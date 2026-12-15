import json
from hashlib import sha256
from pathlib import Path

import pytest

from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.discovery import inspect_blobs, inspect_local
from tests.models.fixtures import safetensors


def test_scan_reports_observed_tensor_shapes_and_explicit_config_for_indexed_sources(
    tmp_path: Path,
) -> None:
    config = {
        "model_type": "qwen3",
        "head_dim": 128,
        "intermediate_size": 768,
        "tie_word_embeddings": False,
        "vocab_size": 4096,
        "quantization_config": {"quant_method": "exl3", "bits": 4.5},
        "tensor.weight": "F16:1000",
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "quantization_config.json").write_text('{"quant_method":"exl3","bits":4.5}')
    (tmp_path / "a.safetensors").write_bytes(safetensors("weight"))
    (tmp_path / "b.safetensors").write_bytes(safetensors("layer.trellis"))
    index = {"weight_map": {"weight": "a.safetensors", "layer.trellis": "b.safetensors"}}
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps(index))

    (variant,) = inspect_local(tmp_path).variants

    assert dict(variant.metadata) == {
        "head_dim": 128,
        "intermediate_size": 768,
        "tie_word_embeddings": False,
        "vocab_size": 4096,
        "quant_method": "exl3",
        "quant_bits": 4.5,
        "tensor.layer.trellis": "F32:1",
        "tensor.weight": "F32:1",
    }
    assert "quantization_config.json" in {item.name for item in variant.files}


@pytest.mark.parametrize(
    "config",
    [
        {"vocab_size": True},
        {"head_dim": 0},
        {"intermediate_size": -1},
        {"tie_word_embeddings": 0},
        {"quantization_config": {"quant_method": ["exl3"]}},
        {"quantization_config": {"quant_method": "exl3", "bits": True}},
    ],
)
def test_scan_rejects_ambiguous_native_model_facts_in_config(
    tmp_path: Path, config: dict[str, object]
) -> None:
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "weights.safetensors").write_bytes(safetensors("a"))

    with pytest.raises(Problem) as refusal:
        inspect_local(tmp_path)

    assert refusal.value.reason == Reason.INVALID


def test_scan_rejects_contradictory_quantization_sources(tmp_path: Path) -> None:
    (tmp_path / "weights.safetensors").write_bytes(safetensors("a"))
    (tmp_path / "config.json").write_text('{"quantization_config":{"quant_method":"exl3"}}')
    (tmp_path / "quantization_config.json").write_text('{"quant_method":"other"}')

    with pytest.raises(Problem) as refusal:
        inspect_local(tmp_path)

    assert refusal.value.reason == Reason.INVALID


@pytest.mark.parametrize("local", [True, False])
def test_scan_hashes_rad_without_inventing_compatibility(tmp_path: Path, local: bool) -> None:
    raw = b"opaque fixture, not a known model"
    name = "custom.rad"
    digest = sha256(raw).hexdigest()
    path = tmp_path / (name if local else digest)
    path.write_bytes(raw)
    pin = PinnedFile(name, "https://example.invalid/file.rad", len(raw), digest)

    scan = inspect_local(path) if local else inspect_blobs(tmp_path / "files", tmp_path, (pin,))

    (variant,) = scan.variants
    assert variant.format == "rad"
    assert variant.architecture is None
    assert not variant.quantization
    assert not variant.tensors
    assert not variant.metadata
    (file,) = variant.files
    assert file.sha256 == digest
    assert file.name == name
    assert file.size == len(raw)


def test_scan_rejects_empty_rad_file(tmp_path: Path) -> None:
    path = tmp_path / "empty.rad"
    path.touch()

    with pytest.raises(Problem) as refusal:
        inspect_local(path)

    assert refusal.value.reason == Reason.INVALID
