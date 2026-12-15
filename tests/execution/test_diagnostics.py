import pytest

from llm_recipes.application.diagnostics import Check, Doctor, Evidence
from llm_recipes.domain.contracts import Problem, Reason


def test_diagnose_reports_changed_identity_when_fresh_evidence_differs() -> None:
    doctor = Doctor(lambda scope, target: (Check(scope, lambda: target, "image-a"),), lambda: 10)

    (finding,) = doctor.diagnose("image", "image-b")

    assert finding.subject == "image"
    assert (finding.expected, finding.observed) == ("image-a", "image-b")
    assert finding.observed_at == 10
    assert finding.reason == Reason.CHANGED
    assert finding.remedy


@pytest.mark.parametrize("reason", [Reason.DENIED, Reason.INTERACTIVE, Reason.FAILED])
def test_diagnose_preserves_blocker_without_inventing_drift_when_probe_fails(
    reason: Reason,
) -> None:
    def blocked() -> str:
        raise Problem(reason, "Inspection blocked", remedy="Retry inspection")

    doctor = Doctor(lambda *_: (Check("model", blocked, "recorded"),))

    (finding,) = doctor.diagnose("profile")

    assert finding.reason == reason
    assert not finding.observed
    assert finding.expected == "recorded"
    assert finding.remedy == "Retry inspection"


def test_diagnose_withholds_drift_when_evidence_stale() -> None:
    check = Check("device", lambda: Evidence("old", 2, fresh=False), "expected")

    (finding,) = Doctor(lambda *_: (check,), lambda: 5).diagnose("device")

    assert not finding.fresh
    assert finding.reason == Reason.UNAVAILABLE
    assert finding.observed == "old"
    assert finding.observed_at == 2


def test_diagnose_distinguishes_skipped_and_missing_when_tool_optional() -> None:
    def absent() -> str:
        raise Problem(Reason.MISSING, "Not installed")

    doctor = Doctor(lambda *_: (Check("profile", None), Check("tool", absent, optional=True)))

    skipped, missing = doctor.diagnose("system")

    assert skipped.detail == "Skipped"
    assert missing.reason == Reason.MISSING
    assert missing.severity == "info"
