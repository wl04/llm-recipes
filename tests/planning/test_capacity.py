from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from llm_recipes.domain.capacity import Allocation, Demand, Device, Fit, estimate
from llm_recipes.domain.contracts import Problem

GPU = Device("gpu:a", 200, 10, 6, (32, 48), 4, offload_bytes=8, weights_id="model-a")
HOST = Device("host", 100, 5, 10, (), 0)
REQUEST = Demand(8, 1, 16, "dense", (GPU, HOST), ((30, 40), (40, 25, 20)), "tensor inventory")


def test_estimate_separates_shards_cache_offload_and_peak_live_disk() -> None:
    result = estimate(REQUEST)

    assert result.fit is Fit.FITS
    assert not result.blockers
    assert result.peak_disk == 85
    assert {(a.device, a.component): a.bytes for a in result.allocations} == {
        ("gpu:a", "weights"): 72,
        ("gpu:a", "cache"): 64,
        ("gpu:a", "buffers"): 6,
        ("gpu:a", "safety"): 10,
        ("host", "weights"): 0,
        ("host", "cache"): 0,
        ("host", "buffers"): 10,
        ("host", "safety"): 5,
        ("host", "offload"): 8,
    }
    assert {a.confidence for a in result.allocations} == {"calculated", "exact"}
    assert all(a.source for a in result.allocations)
    assert result.assumptions


@pytest.mark.parametrize(
    ("context", "slots", "bits", "fit"),
    [
        (8, 1, 16, Fit.FITS),
        (16, 1, 16, Fit.WARNING),
        (8, 2, 16, Fit.WARNING),
        (8, 2, 8, Fit.FITS),
        (14, 1, 16, Fit.FITS),
        (15, 1, 16, Fit.WARNING),
    ],
)
def test_estimate_recalculates_fit_without_changing_settings(
    context: int,
    slots: int,
    bits: int,
    fit: Fit,
) -> None:
    request = replace(REQUEST, context=context, slots=slots, cache_bits=bits)

    result = estimate(request)

    assert result.fit is fit
    assert bool(result.warnings) == (fit is Fit.WARNING)
    assert not result.blockers
    assert request.context == context


@given(st.integers(min_value=1, max_value=1024))
def test_estimate_rounds_partial_cache_bytes_up_for_packed_precision(tokens: int) -> None:
    result = estimate(replace(REQUEST, cache_bits=1, context=tokens))

    cache = next(a for a in result.allocations if a.device == GPU.name and a.component == "cache")
    assert cache.bytes is not None
    assert 4 * tokens <= 8 * cache.bytes < 4 * tokens + 8


@pytest.mark.parametrize(
    "request_facts",
    [
        replace(REQUEST, layout="hybrid"),
        replace(REQUEST, layout=None),
        replace(REQUEST, cache_bits=None),
        replace(REQUEST, devices=(GPU,)),
        replace(REQUEST, devices=(replace(GPU, fresh=False), HOST)),
        replace(REQUEST, devices=(replace(GPU, capacity_bytes=None), HOST)),
        replace(REQUEST, devices=(replace(GPU, kv_elements_per_token=None), HOST)),
        replace(REQUEST, devices=(replace(GPU, offload_bytes=None), HOST)),
        replace(REQUEST, devices=(replace(GPU, weights=(32, None)), HOST)),
        replace(REQUEST, devices=(replace(GPU, weights=(), offload_bytes=0), HOST)),
        replace(REQUEST, devices=(GPU, replace(HOST, buffer_bytes=None))),
        replace(REQUEST, devices=(GPU, replace(HOST, safety_bytes=None))),
        replace(REQUEST, extras=(Allocation("host", "vision", None, "projector"),)),
        replace(REQUEST, extras=(Allocation("gpu:a", "draft", 1, "manifest", fresh=False),)),
    ],
)
def test_estimate_blocks_false_fit_when_required_facts_are_missing(request_facts: Demand) -> None:
    result = estimate(request_facts)

    assert result.fit is Fit.UNKNOWN
    assert result.blockers
    assert all(a.confidence == "unknown" for a in result.allocations if a.bytes is None)


def test_estimate_keeps_unknown_staging_peak_distinct_from_no_staging() -> None:
    unknown = estimate(replace(REQUEST, stages=((10, None), (20,))))
    none = estimate(replace(REQUEST, stages=()))

    assert unknown.peak_disk is None
    assert unknown.blockers
    assert none.peak_disk == 0
    assert not none.blockers


def test_estimate_does_not_pool_host_and_dedicated_memory_with_optional_assets() -> None:
    second = Device("gpu:b", 40, 8, 0, (16,), 1)
    draft = Allocation("gpu:b", "draft", 1, "draft tensors")
    vision = Allocation("host", "vision", 78, "projector tensors")

    result = estimate(replace(REQUEST, devices=(GPU, second, HOST), extras=(draft, vision)))

    assert result.fit is Fit.WARNING
    assert len(result.warnings) == 2
    assert any("host" in warning for warning in result.warnings)
    assert any("gpu:b" in warning for warning in result.warnings)
    assert not result.blockers


def test_estimate_counts_shared_weights_once_but_private_concurrent_caches_separately() -> None:
    shared = Allocation("gpu:a", "weights", 72, "running", shared_id="model-a")
    private = Allocation("gpu:a", "cache", 25, "running")

    one = estimate(replace(REQUEST, extras=(shared, private)))
    two = estimate(replace(REQUEST, extras=(shared, private, private)))

    assert one.fit is Fit.FITS
    assert two.fit is Fit.WARNING
    assert sum(a.shared_id == "model-a" for a in two.allocations) == 1


def test_estimate_uses_measurement_upper_bound_only_for_the_exact_selection() -> None:
    request = replace(REQUEST, model="sha-a", runtime="image-a", settings=(("batch", 2),))
    measured = Allocation(
        "gpu:a",
        "draft",
        40,
        "local calibration",
        confidence="measured",
        upper_bytes=50,
        calibration=request.calibration_key("gpu:a"),
    )
    calibrated = replace(request, extras=(measured,))

    assert estimate(calibrated).fit is Fit.WARNING
    for changed in (
        replace(calibrated, model="sha-b"),
        replace(calibrated, runtime="image-b"),
        replace(calibrated, settings=(("batch", 3),)),
        replace(calibrated, slots=2),
        replace(calibrated, extras=(replace(measured, device="host"),)),
        replace(
            calibrated,
            devices=(replace(GPU, name="gpu:b"), HOST),
            extras=(replace(measured, device="gpu:b"),),
        ),
    ):
        assert estimate(changed).fit is Fit.UNKNOWN


@pytest.mark.parametrize(
    "invalid",
    [
        replace(REQUEST, slots=0),
        replace(REQUEST, context=True),
        replace(REQUEST, cache_bits=-1),
        replace(REQUEST, stages=((10, -1),)),
        replace(REQUEST, devices=(GPU, GPU, HOST)),
        replace(REQUEST, devices=(replace(GPU, offload_bytes=81), HOST)),
        replace(REQUEST, devices=(replace(GPU, weights=(80, -1)), HOST)),
        replace(REQUEST, extras=(Allocation("gpu:a", "draft", 5, "draft", upper_bytes=4),)),
        replace(REQUEST, extras=(Allocation("gpu:a", "weights", 3, "other", shared_id="model-a"),)),
    ],
)
def test_estimate_rejects_inconsistent_allocation_facts(invalid: Demand) -> None:
    with pytest.raises(Problem):
        estimate(invalid)
