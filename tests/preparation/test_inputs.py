from dataclasses import asdict, replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.preparation.assessment import Selection
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.capacity import Demand
from llm_recipes.domain.contracts import Options, Problem, Reason, digest
from llm_recipes.infrastructure.hardware import GPU
from tests.models.fixtures import gguf
from tests.preparation.test_assessment import CHECK, CONTEXT, HOST, demand
from tests.runtimes.test_publication import staged as staged

DEVICE = GPU("test-host", "0000:01:00.0", "0x1234", 1, "gfx1100", 200, "/dev/dri/renderD128", (1,))


def native(settings: Options) -> Demand:
    result = demand(settings)
    return replace(result, devices=(replace(result.devices[0], name=DEVICE.claim), HOST))


@pytest.mark.parametrize("changed", ["model", "helper"])
def test_select_binds_verified_registered_files_and_rejects_drift_before_estimation(
    tmp_path: Path, staged: tuple[Path, str], changed: str
) -> None:
    directory, pin = staged
    model = tmp_path / "weights.gguf"
    model.write_bytes(gguf("tiny"))
    app = launcher(None, True, authority=tmp_path / "authority")
    store = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    for scope, intent in (
        (Workspace.MODELS, import_request((model,), "symlink")),
        (Workspace.RUNTIMES, Request("runtimes.install", str(directory), (("digest", pin),))),
    ):
        review = ops.preview(intent, app.observe(scope))
        receipt = ops.approve(review, intent.operation)
        assert isinstance(receipt, Receipt)
        assert app.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    materials = app.materials(store)
    (variant,) = materials.models.catalog.list(Kind.VARIANT)
    (release,) = materials.models.catalog.list(Kind.RELEASE)
    inputs = materials.inputs(variant.id, release.id, (DEVICE,))

    selection = inputs.selection((CONTEXT,))
    assessment = selection.assess((), native, lambda _: (CHECK,))

    assert assessment.selection.runtime == pin
    assert assessment.selection.model == digest(asdict(materials.variant(variant.id)))
    assert assessment.estimate.fit == "fits"
    assert not assessment.compatibility.blockers
    assert inputs.variant.tensors == ("weight",)
    if changed == "helper":
        helper = inputs.bundle.source / "serve/entry.py"
        helper.chmod(0o600)
        helper.write_bytes(b"other")
        helper.chmod(0o444)
    else:
        model.write_bytes(gguf("other"))
    with pytest.raises(Problem) as error:
        materials.inputs(variant.id, release.id, (DEVICE,))
    assert error.value.reason == Reason.CHANGED


def bound(gpu: GPU) -> Selection:
    from llm_recipes.application.models import Variant
    from llm_recipes.application.preparation.assessment import Inputs

    bundle = Bundle(
        Path("/bundle"),
        "a" * 64,
        "fixture",
        "1",
        "linux/amd64",
        "gfx1100",
        (),
        "fixture-v1",
        (),
        (),
        40,
    )
    variant = Variant("gguf", "test", ("F32",), ("weight",), ())
    return Inputs(variant, bundle, (gpu,)).selection((CONTEXT,))


def test_assess_blocks_incompatible_architecture_even_if_native_checks_pass() -> None:
    result = bound(replace(DEVICE, gfx="gfx1201")).assess((), native, lambda _: (CHECK,))

    assert result.compatibility.outcome == "unsupported"
    assert not result.rank().eligible


def test_assess_refuses_capacity_larger_than_observed_dedicated_memory() -> None:
    with pytest.raises(Problem) as error:
        bound(replace(DEVICE, vram_bytes=128)).assess((), native, lambda _: (CHECK,))

    assert error.value.reason == Reason.CHANGED


def test_assess_distinguishes_gpu_replacement_at_same_pci_address() -> None:
    original = bound(DEVICE).assess((), native, lambda _: (CHECK,))
    other = bound(replace(DEVICE, unique_id=2)).assess((), native, lambda _: (CHECK,))

    assert original.selection != other.selection


@pytest.mark.parametrize("field", ["release", "model", "devices"])
def test_assess_rejects_mixed_input_snapshots_after_selection_change(field: str) -> None:
    selection = bound(DEVICE)
    with pytest.raises(Problem) as error:
        replace(
            selection,
            model="other" if field == "model" else selection.model,
            release="other" if field == "release" else selection.release,
            devices=("gpu:other",) if field == "devices" else selection.devices,
        )
    assert error.value.reason == Reason.CHANGED
