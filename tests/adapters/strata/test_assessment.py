from dataclasses import replace

import pytest

from llm_recipes.adapters.strata import resolve
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit


@pytest.mark.parametrize("types", [(), ("unsupported",)])
def test_resolve_withholds_fit_for_unknown_weight_layout(
    inputs: Inputs, types: tuple[str, ...]
) -> None:
    variant = replace(inputs.variant, quantization=types)

    plan = resolve(replace(inputs, variant=variant), host_bytes=64 << 30)

    assert plan.assessment.compatibility.blockers
    assert plan.assessment.estimate.fit == Fit.UNKNOWN


def test_resolve_reports_buffer_allowances_as_estimates(inputs: Inputs) -> None:
    plan = resolve(inputs, host_bytes=64 << 30)

    buffers = [a for a in plan.assessment.estimate.allocations if a.component == "buffers"]
    assert len(buffers) == 2
    assert all(a.confidence == "calculated" for a in buffers)
