import pytest
from hypothesis import given
from hypothesis import strategies as st

from llm_recipes.domain.compatibility import Check, Outcome, assess
from llm_recipes.domain.contracts import Problem

ENGINE = Check("engine", True, "Release supports this architecture", "")
DRIVER = Check("driver", None, "Missing version", "Probe the driver")
CONVERSION = Check("layout", True, "Requires packing", "Convert the shards", preparation=True)
DRAFT = Check("draft", False, "Unsupported quantization", "Disable the draft")


def test_assess_reports_compatible_without_claiming_installation_or_verification() -> None:
    result = assess((ENGINE,))

    assert result.outcome is Outcome.COMPATIBLE
    assert not result.blockers
    assert not result.preparations
    assert result.checks == (ENGINE,)


def test_assess_allows_preparation_with_advisory_uncertainty() -> None:
    memory = Check("memory", None, "No calibration", "Inspect memory demand", critical=False)

    result = assess((CONVERSION, memory))

    assert result.outcome is Outcome.PREPARATION_REQUIRED
    assert result.preparations == ("layout: Requires packing. Convert the shards",)
    assert result.warnings == ("memory: No calibration. Inspect memory demand",)
    assert not result.blockers


@pytest.mark.parametrize("checks", [(), (DRIVER,), (CONVERSION, DRIVER)])
def test_assess_blocks_execution_without_critical_evidence(checks: tuple[Check, ...]) -> None:
    result = assess(checks)

    assert result.outcome is Outcome.UNKNOWN
    assert result.blockers


@given(st.permutations((ENGINE, DRIVER, DRAFT, CONVERSION)))
def test_assess_retains_critical_blockers_when_any_dimension_is_unsupported(
    checks: list[Check],
) -> None:
    result = assess(tuple(checks))

    assert result.outcome is Outcome.UNSUPPORTED
    assert set(result.blockers) == {
        "draft: Unsupported quantization. Disable the draft",
        "driver: Missing version. Probe the driver",
    }


def test_assess_refuses_preparation_as_proof_of_an_unknown_route() -> None:
    with pytest.raises(Problem):
        assess((Check("conversion", None, "Route unknown", "Probe", preparation=True),))
