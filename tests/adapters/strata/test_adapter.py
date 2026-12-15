from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import resolve, verify_outputs
from llm_recipes.application.models import Variant
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Options, Problem

from .fixture import write_pack


def test_resolve_plans_only_pack_for_text(inputs: Inputs) -> None:
    plan = resolve(inputs, served_id="stable.1", host_bytes=64 << 30)

    assert not plan.assessment.compatibility.blockers
    assert plan.assessment.estimate.fit == Fit.FITS
    assert plan.model_id == "stable.1"
    assert plan.port == 8000
    assert plan.argv == ("/runtime/start", "--model", "/model", "8192", "text", "plain", "stable.1")
    (pack,) = plan.conversions
    assert pack.role == "pack"
    assert pack.files == inputs.variant.files
    assert pack.argv == (
        "/runtime/convert",
        "--model",
        "/model",
        "--output",
        "/output",
        "pack",
        "bf16",
    )
    assert "pack/tokenizer/chat_template.jinja" in pack.outputs
    assert "pack/compat-bf16.json" in pack.outputs


def test_resolve_increases_cache_without_repacking_for_longer_context(inputs: Inputs) -> None:
    short = resolve(inputs, (("context", 1024),))
    long = resolve(inputs, (("context", 2048),))

    assert short.conversions == long.conversions
    assert short.assessment.estimate.fit == Fit.UNKNOWN
    assert [
        item.bytes
        for plan in (short, long)
        for item in plan.assessment.estimate.allocations
        if item.device != "host" and item.component == "cache"
    ] == [524288, 1048576]


def test_resolve_changes_identity_for_converter_settings_or_shard_digest(inputs: Inputs) -> None:
    (pack,) = resolve(inputs).conversions
    (native,) = resolve(inputs, (("compat_bf16", False),)).conversions
    (file,) = inputs.variant.files
    variant = replace(inputs.variant, files=(replace(file, sha256="a" * 64),))
    (other,) = resolve(replace(inputs, variant=variant)).conversions

    assert len({pack.key, native.key, other.key}) == 3
    assert native.argv[-1] == "native"
    assert "pack/compat-bf16.json" not in native.outputs


@pytest.mark.parametrize("key", ["vision", "mtp"])
def test_resolve_blocks_missing_enabled_asset(inputs: Inputs, key: str) -> None:
    plan = resolve(inputs, ((key, True),))

    assert plan.assessment.compatibility.blockers
    assert plan.assessment.estimate.fit == Fit.UNKNOWN


def test_resolve_adds_pinned_projector_and_draft_without_repacking(inputs: Inputs) -> None:
    (source,) = inputs.variant.files
    projector = replace(
        source,
        name="mmproj.gguf",
        size=907543008,
        sha256="b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
    )
    vision = Variant("gguf", "clip", ("BF16",), ("v.patch_embd.weight",), (projector,))
    draft = Variant(
        "strata-mtp",
        "qwen4exp",
        ("BF16",),
        ("mtp.test",),
        tuple(
            replace(source, name=n)
            for n in ("mtp-inventory.json", "mtp-manifest.json", "mtp.test.bin")
        ),
        (
            ("repository", "Qwen/Qwen3.8-Flash-Next"),
            ("revision", "de4b8e4d43b917e7706784d8bb445c9af86a3540"),
        ),
    )
    options: Options = (("vision", True), ("mtp", True))

    plan = resolve(inputs, options, projector=vision, mtp=draft, host_bytes=64 << 30)

    assert not plan.assessment.compatibility.blockers
    assert plan.argv[-3:-1] == ("vision", "mtp")
    assert plan.conversions[0] == resolve(inputs).conversions[0]
    assert [c.role for c in plan.conversions] == ["pack", "projector", "mtp"]
    assert "mtp/draft_vocab.bin" in plan.conversions[-1].outputs
    assert {"vision", "draft"} <= {a.component for a in plan.assessment.estimate.allocations}
    altered = replace(draft, metadata=(("revision", "a" * 40),))
    assert resolve(inputs, options, projector=vision, mtp=altered).assessment.compatibility.blockers


@pytest.mark.parametrize("overrides", [(("context", 1025),), (("argv", "run"),), (("mtp", 1),)])
def test_resolve_refuses_invalid_native_settings(inputs: Inputs, overrides: Options) -> None:
    with pytest.raises(Problem):
        resolve(inputs, overrides)


def test_resolve_refuses_unsafe_model_id(inputs: Inputs) -> None:
    with pytest.raises(Problem):
        resolve(inputs, served_id="--help")


def test_resolve_blocks_unknown_header_and_incompatible_device(inputs: Inputs) -> None:
    missing = replace(inputs.variant, metadata=())
    unknown = resolve(replace(inputs, variant=missing), host_bytes=64 << 30)
    mismatch = resolve(replace(inputs, devices=(replace(inputs.devices[0], gfx="gfx1100"),)))

    assert unknown.assessment.compatibility.outcome == Outcome.UNKNOWN
    assert unknown.assessment.estimate.fit == Fit.UNKNOWN
    assert mismatch.assessment.compatibility.outcome == Outcome.UNSUPPORTED


def test_resolve_rejects_incomplete_expert_set_or_unknown_quantization(inputs: Inputs) -> None:
    for variant in (
        replace(inputs.variant, tensors=("token_embd.weight",)),
        replace(inputs.variant, quantization=("unknown",)),
        replace(inputs.variant, architecture="llama"),
    ):
        plan = resolve(replace(inputs, variant=variant))

        assert plan.assessment.compatibility.outcome == Outcome.UNSUPPORTED


@pytest.mark.parametrize(
    "name", ["index.txt", "native_experts.txt", "conversions.json", "compat-bf16.json"]
)
def test_verify_outputs_refuses_corrupt_native_evidence(
    inputs: Inputs, tmp_path: Path, name: str
) -> None:
    (pack,) = resolve(inputs).conversions
    write_pack(tmp_path, pack.files)
    verify_outputs(pack, tmp_path)
    (tmp_path / "pack" / name).write_bytes(b"?")

    with pytest.raises(Problem):
        verify_outputs(pack, tmp_path)
