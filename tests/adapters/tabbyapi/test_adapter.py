from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import tabbyapi
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Options, Problem
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .fixture import write_model


def test_resolve_binds_served_id_and_default_text_without_optional_sources(inputs: Inputs) -> None:
    plan = tabbyapi.resolve(inputs, host_bytes=32 << 30, served_id="Qwen.3-4bpw")

    assert plan.assessment.compatibility.outcome == Outcome.COMPATIBLE
    assert plan.assessment.estimate.fit == Fit.FITS
    assert plan.assessment.estimate.peak_disk == 0
    assert plan.conversions == ()
    assert plan.model_id == "Qwen.3-4bpw"
    assert plan.port == 8000
    assert plan.argv == (
        "/runtime/start",
        "--model",
        "/model",
        "tabbyapi",
        "4096",
        "plain",
        "4",
        "Qwen.3-4bpw",
    )
    assert tabbyapi.valid_command(plan.argv)
    assert not any(a.component == "draft" for a in plan.assessment.estimate.allocations)


@pytest.mark.parametrize(("context", "bits", "expected"), [(1024, 4, 65536), (4096, 8, 524288)])
def test_resolve_estimates_single_slot_kv_from_selected_geometry(
    inputs: Inputs, context: int, bits: int, expected: int
) -> None:
    plan = tabbyapi.resolve(inputs, (("context", context), ("cache_bits", bits)))

    assert plan.assessment.estimate.fit == Fit.UNKNOWN
    gpu = inputs.devices[0].claim
    assert [
        a.bytes
        for a in plan.assessment.estimate.allocations
        if a.device == gpu and a.component == "cache"
    ] == [expected]
    assert plan.argv[4:7] == (str(context), "plain", str(bits))


@pytest.mark.parametrize("architecture", ["qwen3", "llama"])
def test_resolve_accepts_split_native_dense_models_then_rejects_removed_shard(
    inputs: Inputs, tmp_path: Path, architecture: str
) -> None:
    folder = write_model(tmp_path / "split", split=True, architecture=architecture)
    (variant,) = inspect_local(folder).variants

    plan = tabbyapi.resolve(replace(inputs, variant=variant))
    (folder / "model-00002-of-00002.safetensors").unlink()
    scan = inspect_local(folder)

    assert plan.assessment.compatibility.outcome == Outcome.COMPATIBLE
    assert scan.blockers
    assert not scan.variants
    incomplete = replace(variant, files=variant.files[1:])
    assert tabbyapi.resolve(replace(inputs, variant=incomplete)).assessment.compatibility.blockers


@pytest.mark.parametrize("field", ["omit", "wrong_shape"])
@pytest.mark.parametrize("suffix", ["suh", "svh", "trellis"])
def test_resolve_blocks_incomplete_exl3_projection_before_planning_gpu_work(
    inputs: Inputs, tmp_path: Path, field: str, suffix: str
) -> None:
    key = f"model.layers.0.self_attn.k_proj.{suffix}"
    path = write_model(
        tmp_path / "bad",
        omit=key if field == "omit" else "",
        wrong_shape=key if field == "wrong_shape" else "",
    )
    (variant,) = inspect_local(path).variants

    plan = tabbyapi.resolve(replace(inputs, variant=variant), host_bytes=32 << 30)

    assert plan.assessment.compatibility.outcome == Outcome.UNSUPPORTED
    assert plan.assessment.estimate.fit == Fit.UNKNOWN
    assert not plan.conversions


@pytest.mark.parametrize(
    "settings",
    [
        (("context", True),),
        (("context", 1025),),
        (("context", 768),),
        (("vision", True),),
        (("cache_bits", "4"),),
        (("draft_bits", 5),),
        (("draft", 1),),
        (("api_key", "bad"),),
    ],
)
def test_resolve_refuses_unreviewable_settings(inputs: Inputs, settings: Options) -> None:
    with pytest.raises(Problem):
        tabbyapi.resolve(inputs, settings)


def test_resolve_blocks_incompatible_context_device_or_missing_facts(inputs: Inputs) -> None:
    gpu = inputs.devices[0]
    other = replace(gpu, pci="0000:04:00.0")
    missing = replace(inputs.variant, metadata=())
    for selected, settings in (
        (inputs, (("context", 16384),)),
        (replace(inputs, devices=(replace(gpu, gfx="gfx1100"),)), ()),
        (replace(inputs, devices=(gpu, other)), ()),
        (replace(inputs, variant=missing), ()),
    ):
        plan = tabbyapi.resolve(selected, settings, host_bytes=32 << 30)

        assert plan.assessment.compatibility.blockers
        assert plan.assessment.estimate.fit == Fit.UNKNOWN


def test_valid_command_refuses_unsafe_scalars_paths_and_extra_arguments(inputs: Inputs) -> None:
    argv = tabbyapi.resolve(inputs).argv
    with pytest.raises(Problem):
        tabbyapi.resolve(inputs, served_id="../model")
    for index, bad in enumerate(("/bin/sh", "-c", "/tmp", "other", "04096", "--draft", "2", "..")):
        assert not tabbyapi.valid_command((*argv[:index], bad, *argv[index + 1 :]))
    assert not tabbyapi.valid_command((*argv, "--api-key"))
    assert not tabbyapi.valid_command(argv[:-1])
