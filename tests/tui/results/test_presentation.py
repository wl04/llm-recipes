from dataclasses import asdict

import pytest

from llm_recipes.application.benchmarking import Evidence, Metric
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.domain.contracts import canonical
from llm_recipes.tui.workspaces.results.presentation import evidence


def report(result: Evidence) -> Resource:
    payload = canonical(
        {
            "schema": 1,
            "provider": "test",
            "version": "3",
            "preset": "small",
            "requested": ["search"],
            "result": asdict(result),
            "identity": {"telemetry_warning": None, "telemetry_samples": 0},
            "artifacts": ["benchmark.json"],
        }
    )
    return Resource("report:test", Kind.REPORT, "test small", payload)


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "unsupported"])
def test_evidence_omits_default_zero_when_no_requests_were_confirmed(outcome: str) -> None:
    text = evidence(report(Evidence(outcome)))

    assert "Failures: unavailable" in text
    assert "Metrics unavailable" in text
    assert "Telemetry samples: 0" in text
    assert "Telemetry warning" not in text


def test_evidence_distinguishes_unsupported_probe_from_unrecognized_native_schema() -> None:
    probe = Evidence("unsupported", warnings=("No confirmed benchmark result",))
    unknown = Evidence("unsupported", schema=88, warnings=("Unrecognized results schema",))

    unavailable = evidence(report(probe))
    unrecognized = evidence(report(unknown))

    assert "Unrecognized native schema" not in unavailable
    assert "No confirmed benchmark result" in unavailable
    assert "Metrics unavailable" in unavailable
    assert "Unrecognized native schema" in unrecognized
    assert "native schema: 88" in unrecognized


def test_evidence_preserves_zero_and_units_for_completed_samples() -> None:
    metric = Metric("error rate", 0, "%", 12, "requests")
    confirmed = Evidence("complete", 55, "demo", ("search",), (metric,))

    text = evidence(report(confirmed))

    assert "Failures: 0" in text
    assert "error rate: 0 % / 12 samples / requests" in text
    assert "native schema: 55" in text
