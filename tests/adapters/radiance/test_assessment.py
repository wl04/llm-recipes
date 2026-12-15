from dataclasses import replace

import pytest

from llm_recipes.adapters.radiance import resolve
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit


def test_resolve_projects_hybrid_and_host_allowances_for_pinned_model(inputs: Inputs) -> None:
    short = resolve(inputs, (("context", 1024),), host_bytes=64 << 30).assessment.estimate
    long = resolve(inputs, (("context", 2048),), host_bytes=64 << 30).assessment.estimate

    assert short.fit == Fit.WARNING
    assert not short.blockers
    assert short.peak_disk == 0
    assert any("exceeds" in message for message in short.warnings)
    assert all(item.confidence == "calculated" for item in short.allocations)
    gpu = {item.component: item.bytes for item in short.allocations if item.device != "host"}
    host = {item.component: item.bytes for item in short.allocations if item.device == "host"}
    assert gpu == {
        "weights": 22 << 30,
        "cache": 41943040,
        "indexer": 10485760,
        "scales": 6553600,
        "recurrent": 62914560,
        "buffers": 2 << 30,
        "safety": 1 << 30,
    }
    assert host == {
        "weights": inputs.variant.files[0].size,
        "cache": 0,
        "buffers": 1 << 30,
        "safety": 2 << 30,
    }
    assert any(item.bytes == 83886080 and item.component == "cache" for item in long.allocations)


def test_resolve_warns_about_uncertainty_even_below_capacity(inputs: Inputs) -> None:
    gpu = replace(inputs.devices[0], vram_bytes=64 << 30)

    estimate = resolve(replace(inputs, devices=(gpu,)), host_bytes=64 << 30).assessment.estimate

    assert estimate.fit == Fit.WARNING
    assert any("hybrid" in message for message in estimate.warnings)
    assert not any("exceeds" in message for message in estimate.warnings)
    assert any("hybrid" in text and "266240" in text for text in estimate.assumptions)


@pytest.mark.parametrize("host_bytes", [None, 0])
def test_resolve_blocks_unknown_host_capacity(inputs: Inputs, host_bytes: int | None) -> None:
    estimate = resolve(inputs, host_bytes=host_bytes).assessment.estimate

    assert estimate.fit == Fit.UNKNOWN
    assert any("host" in blocker for blocker in estimate.blockers)
