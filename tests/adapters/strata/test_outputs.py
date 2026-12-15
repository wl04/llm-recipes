from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import resolve, verify_outputs
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .fixture import DENSE_PREFIX, TENSORS, gguf, write_pack


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("output_norm.weight", "invented.weight"),
        ("output_norm.weight", "token_embd.weight"),
        ("blk.0.attn_q.weight", "per_layer_token_embd.weight"),
        ("blk.0.attn_q.weight", "blk.0.ffn_down_exps.weight"),
        ("0 2 64 32", "0 2 64 0"),
        ("0 2 64 32", "0 2 0 32"),
        ("0 2 64 32", "0 2 65 32"),
        ("64 32 8 0 0 0 1", "64 32 4 0 0 0 1"),
        ("64 32 8 0 0 0 1", "64 16 8 0 0 0 1"),
        ("64 32 8 0 0 0 1", "0 32 8 0 0 0 1"),
        ("0 2 64 32", "0 9 64 32"),
        ("256 0 32 2 8 0 32", "256 0 32 2 0 0 1"),
        ("pool 256", "pool 128"),
        ("128 16 4 2", "128 16 8 1"),
        ("128 16 4 2", "128 16 2 4"),
        ("32 2 8 0 32", "64 1 8 0 32"),
        ("0 5 0 32", "0 4 0 32"),
        ("0 4 128 16", "0 5 128 16"),
    ],
)
def test_verify_outputs_refuses_corrupt_dense_layout_with_matching_row_count(
    inputs: Inputs, tmp_path: Path, original: str, replacement: str
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/index.txt"
    text = index.read_text()
    assert original in text
    index.write_text(text.replace(original, replacement, 1))

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)


def test_verify_outputs_refuses_missing_native_matrix_with_adjusted_count(
    inputs: Inputs, tmp_path: Path
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/index.txt"
    header, counts, *rows = index.read_text().splitlines()
    index.write_text("\n".join([header, counts.replace("tensors 5", "tensors 4"), *rows[:-1]]))

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)


def test_verify_outputs_refuses_shape_only_substitution_for_stored_router(
    inputs: Inputs, tmp_path: Path
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/index.txt"
    text = index.read_text().replace("4 192 16 192 16 4 2 0 0 1", "0 0 0 192 0 4 2 8 0 32")
    index.write_text(text.replace("256", "192"))

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("n_expert 2", "n_expert 1"),
        ("total 192", "total 96"),
        ("1 1 1 96 48", "0 1 1 96 48"),
        ("1 1 1 96 48", "1 1 1 0 48"),
        ("1 1 1 96 48", "1 1 1 96 0"),
        ("1 1 1 96 48", "1 1 1 96 47"),
        ("1 1 1 96 48", "1 1 8 96 48"),
        ("1 1 1 96 48", "1 8 1 96 48"),
    ],
)
def test_verify_outputs_refuses_mismatched_expert_geometry_with_valid_shard_offsets(
    inputs: Inputs, tmp_path: Path, original: str, replacement: str
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/native_experts.txt"
    text = index.read_text()
    assert original in text
    index.write_text(text.replace(original, replacement))

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)


@pytest.mark.parametrize("damage", ["duplicate", "partial", "swapped", "truncated"])
def test_verify_outputs_refuses_unverified_expert_coverage_with_plausible_rows(
    inputs: Inputs, tmp_path: Path, damage: str
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/native_experts.txt"
    header, first, other = index.read_text().splitlines()
    fields = other.split()
    if damage == "duplicate":
        fields = first.split()
    elif damage == "partial":
        header = header.replace("total 192", "total 96")
        fields = []
    elif damage == "swapped":
        fields[5], fields[6] = fields[6], fields[5]
    else:
        fields[7] = str(pack.files[0].size - 1)
    index.write_text(f"{header}\n{first}\n{' '.join(fields)}")

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)


@pytest.mark.parametrize("missing", ["blk.0.ffn_gate_inp.weight", "blk.1.ffn_up_exps.weight"])
def test_resolve_blocks_incomplete_routing_block_before_conversion(
    inputs: Inputs, missing: str
) -> None:
    tensors = tuple(name for name in inputs.variant.tensors if name != missing)
    model = replace(inputs.variant, tensors=tensors)

    plan = resolve(replace(inputs, variant=model))

    assert plan.assessment.compatibility.blockers


@pytest.mark.parametrize(
    "key", ["strata.dense.token_embd.weight", "strata.expert.blk.1.ffn_gate_exps.weight"]
)
def test_resolve_blocks_incomplete_source_evidence_before_conversion(
    inputs: Inputs, key: str
) -> None:
    facts = dict(inputs.variant.metadata)
    del facts[key]
    model = replace(inputs.variant, metadata=tuple(facts.items()))

    plan = resolve(replace(inputs, variant=model))

    assert plan.assessment.compatibility.blockers


def test_verify_outputs_accepts_v4_shapes_and_narrowed_storage_with_dense_prefix(
    inputs: Inputs, tmp_path: Path
) -> None:
    def shift(text: str) -> str:
        return text.replace("blk.1.", "blk.2.").replace("blk.0.", "blk.1.")

    shifted = tuple((shift(name), dtype, shape) for name, dtype, shape in TENSORS)
    tensors = (*DENSE_PREFIX, ("ple_conv1d.weight", 0, (2, 2, 2)), *shifted)
    source = tmp_path / "prefix.gguf"
    source.write_bytes(gguf(tensors=tensors, blocks=3))
    (model,) = inspect_local(source).variants
    plan = resolve(replace(inputs, variant=model))
    (pack,) = plan.conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/index.txt"
    header, _, *rows = shift(index.read_text()).splitlines()
    lines = [header.replace("v3", "v4"), "# align 64 pool 512 tensors 9"]
    for row in rows:
        fields = row.split()
        fields.insert(9, "0")
        lines.append(" ".join(fields))
    lines.append("ple_conv1d.weight 0 3 256 32 256 16 2 2 2 0 0 1" + " 0" * 7)
    lines.append("blk.0.ffn_gate.weight 0 2 320 32 320 32 4 2 0 0 0 1" + " 0" * 7)
    lines.append("blk.0.ffn_up.weight 0 2 384 32 384 32 4 2 0 0 0 1" + " 0" * 7)
    lines.append("blk.0.ffn_down.weight 0 2 448 32 448 32 2 4 0 0 0 1" + " 0" * 7)
    index.write_text("\n".join(lines))
    (tmp_path / "pack/dense.bin").write_bytes(bytes(480))

    assert not plan.assessment.compatibility.blockers
    verify_outputs(pack, tmp_path)
