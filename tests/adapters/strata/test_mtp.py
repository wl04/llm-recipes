import hashlib
import json

import pytest

from llm_recipes.adapters.strata import mtp_variant
from llm_recipes.application.models import ModelFile
from llm_recipes.domain.contracts import Problem


def _file(name: str, raw: bytes) -> ModelFile:
    return ModelFile(name, f"/fixture/{name}", hashlib.sha256(raw).hexdigest(), len(raw), 1, 2)


def _source(shape: int = 1) -> tuple[tuple[ModelFile, ...], bytes, bytes]:
    payload = _file("tensors/mtp.test.bin", b"ok")
    row = {"name": "mtp.test", "shape": [shape], "dtype": "BF16"}
    tensor = {**row, "shard": "a.safetensors", "start": 12, "end": 13, "bytes": 2}
    revision = "de4b8e4d43b917e7706784d8bb445c9af86a3540"
    inventory = json.dumps(
        {
            "repo": f"https://huggingface.co/Qwen/Qwen3.8-Flash-Next/resolve/{revision}/",
            "total_bytes": 2,
            "tensors": [tensor],
        }
    ).encode()
    manifest = json.dumps([{**row, "file": payload.name, "sha256": payload.sha256}]).encode()
    files = (_file("mtp-manifest.json", manifest), _file("mtp-inventory.json", inventory), payload)
    return files, inventory, manifest


def test_mtp_variant_returns_bound_tensor_layout_for_consistent_records() -> None:
    files, inventory, manifest = _source()

    variant = mtp_variant(files, inventory, manifest)

    assert variant.files == files
    assert variant.tensors == ("mtp.test",)
    assert variant.quantization == ("BF16",)
    assert variant.format == "strata-mtp"
    assert dict(variant.metadata)["repository"] == "Qwen/Qwen3.8-Flash-Next"


def test_mtp_variant_refuses_mismatched_shape_or_unverified_payload() -> None:
    files, inventory, manifest = _source()
    altered = (*files[:-1], _file("mtp.test.bin", b"no"))

    for invalid in (
        _source(2),
        (altered, inventory, manifest),
        (files, inventory, manifest + b" "),
    ):
        with pytest.raises(Problem):
            mtp_variant(*invalid)
