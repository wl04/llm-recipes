from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import resolve, verify_outputs
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.contracts import Problem

from .fixture import write_pack


def _projection(inputs: Inputs, name: str) -> Inputs:
    model = inputs.variant
    tensors = tuple(name if n == "blk.0.attn_q.weight" else n for n in model.tensors)
    metadata = dict(model.metadata)
    metadata[f"strata.dense.{name}"] = metadata.pop("strata.dense.blk.0.attn_q.weight")
    variant = replace(model, tensors=tensors, metadata=tuple(metadata.items()))
    return replace(inputs, variant=variant)


def test_verify_outputs_accepts_native_q8_ple_key_for_second_block(
    inputs: Inputs, tmp_path: Path
) -> None:
    name = "blk.1.ple_key.weight"
    plan = resolve(_projection(inputs, name), (("compat_bf16", False),))
    (pack,) = plan.conversions
    write_pack(tmp_path, pack.files, compat_bf16=False)
    index = tmp_path / "pack/index.txt"
    index.write_text(index.read_text().replace("blk.0.attn_q.weight", name))

    assert not plan.assessment.compatibility.blockers
    verify_outputs(pack, tmp_path)


@pytest.mark.parametrize(
    ("name", "kind", "length"),
    [("blk.0.ple_key.weight", 4, 128), ("blk.0.attn_q_norm.weight", 2, 256)],
)
def test_verify_outputs_requires_converted_storage_for_quantized_float_roles(
    inputs: Inputs, tmp_path: Path, name: str, kind: int, length: int
) -> None:
    selected = _projection(inputs, name)
    strict = resolve(selected, (("compat_bf16", False),))
    compatible = resolve(selected, (("compat_bf16", True),))
    (pack,) = compatible.conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/index.txt"
    text = index.read_text().replace("blk.0.attn_q.weight", name)
    index.write_text(text)

    assert strict.assessment.compatibility.blockers
    assert not compatible.assessment.compatibility.blockers
    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)

    text = text.replace("pool 256", f"pool {256 + length}")
    row = f"{kind} 256 {length} 256 {length} 32 2 0 0 1"
    index.write_text(text.replace("0 0 0 256 0 32 2 8 0 32", row))
    (tmp_path / "pack/dense.bin").write_bytes(bytes(256 + length))
    verify_outputs(pack, tmp_path)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("qwen4exp.nextn_predict_layers", 1),
        ("qwen4exp.expert_count", 4),
        ("strata.dense.blk.0.attn_q.weight", "99:32:2"),
        ("strata.expert.blk.0.ffn_gate_exps.weight", "0:1:999999:32:4:2:2"),
        ("strata.expert.blk.0.ffn_gate_exps.weight", "0:1:64:31:4:2:2"),
        ("strata.expert.blk.0.ffn_gate_exps.weight", "0:1:64:32"),
    ],
)
def test_resolve_blocks_unsupported_or_inconsistent_source_layout_before_conversion(
    inputs: Inputs, key: str, value: int | str
) -> None:
    facts = dict(inputs.variant.metadata)
    facts[key] = value
    model = replace(inputs.variant, metadata=tuple(facts.items()))

    plan = resolve(replace(inputs, variant=model))

    assert plan.assessment.compatibility.blockers
