from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import resolve, verify_outputs
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Problem

from .fixture import write_pack


def _split(inputs: Inputs, ple: int | None) -> Inputs:
    (original,) = inputs.variant.files
    files = tuple(
        replace(original, name=f"IQ3_XXS/model-{n:05}-of-00003.gguf", sha256=str(n) * 64)
        for n in range(1, 4)
    )
    metadata = dict(inputs.variant.metadata)
    metadata.pop("strata.ple_shard", None)
    if ple is not None:
        metadata["strata.ple_shard"] = ple
    model = replace(
        inputs.variant,
        files=files,
        quantization=("IQ3_XXS", "F32"),
        metadata=tuple(metadata.items()),
    )
    return replace(inputs, variant=model)


def test_resolve_requires_ple_location_for_split_gguf(inputs: Inputs) -> None:
    valid = resolve(_split(inputs, 2))
    absent = resolve(_split(inputs, None))
    misplaced = resolve(_split(inputs, 1))

    assert not valid.assessment.compatibility.blockers
    assert absent.assessment.compatibility.outcome == Outcome.UNKNOWN
    assert misplaced.assessment.compatibility.outcome == Outcome.UNSUPPORTED


def test_resolve_refuses_missing_middle_shard_when_others_exist(inputs: Inputs) -> None:
    split = _split(inputs, 2)
    model = replace(split.variant, files=split.variant.files[::2])

    with pytest.raises(Problem, match="complete GGUF shards"):
        resolve(replace(split, variant=model))


def test_resolve_prevents_false_fit_when_cache_is_hybrid(inputs: Inputs) -> None:
    model = replace(inputs.variant, tensors=(*inputs.variant.tensors, "blk.0.ssm_conv1d.weight"))

    plan = resolve(replace(inputs, variant=model), host_bytes=64 << 30)

    assert plan.assessment.estimate.fit == Fit.UNKNOWN
    assert plan.assessment.compatibility.blockers


def test_resolve_warns_without_incompatibility_on_capacity_overrun(inputs: Inputs) -> None:
    plan = resolve(inputs, host_bytes=1024)

    assert not plan.assessment.compatibility.blockers
    assert plan.assessment.estimate.fit == Fit.WARNING


@pytest.mark.parametrize("version", [4, 5])
def test_verify_outputs_requires_measured_role_shards_for_split_native_experts(
    inputs: Inputs, tmp_path: Path, version: int
) -> None:
    split = _split(inputs, 2)
    metadata = dict(split.variant.metadata)
    for key, value in metadata.items():
        if key.startswith("strata.expert.") and isinstance(value, str):
            shard = "2" if key.endswith("blk.0.ffn_up_exps.weight") else "1"
            metadata[key] = shard + value[1:]
    model = replace(split.variant, metadata=tuple(metadata.items()))
    (pack,) = resolve(replace(split, variant=model)).conversions
    write_pack(tmp_path, pack.files)
    index = tmp_path / "pack/native_experts.txt"
    header, first, second = index.read_text().splitlines()
    header = header.replace("v3:", f"v{version}:").replace("[shard]", "[shard | gate,up,down]")
    shard = "model-00002-of-00003.gguf"
    up = "model-00003-of-00003.gguf"
    index.write_text(f"{header}\n{first} {shard},{up},{shard}\n{second} {shard}\n")
    if version == 5:
        with pytest.raises(Problem, match="Missing"):
            verify_outputs(pack, tmp_path)
        (tmp_path / "pack/hadamard.txt").write_bytes(b"1")

    verify_outputs(pack, tmp_path)
    index.write_text(index.read_text().replace(up, shard))
    with pytest.raises(Problem, match="shard"):
        verify_outputs(pack, tmp_path)


def test_verify_outputs_refuses_changed_converter_flag_for_otherwise_valid_pack(
    inputs: Inputs, tmp_path: Path
) -> None:
    (pack,) = resolve(inputs, (("compat_bf16", False),)).conversions
    write_pack(tmp_path, pack.files, compat_bf16=True)

    with pytest.raises(Problem, match="settings"):
        verify_outputs(pack, tmp_path)


def test_verify_outputs_refuses_substituted_tokenizer_for_otherwise_valid_pack(
    inputs: Inputs, tmp_path: Path
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    tokenizer = tmp_path / "pack/tokenizer/tokenizer.json"
    tokenizer.unlink()
    tokenizer.symlink_to("vocab.json")

    with pytest.raises(Problem, match="regular"):
        verify_outputs(pack, tmp_path)
