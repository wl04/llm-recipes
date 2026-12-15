"""Negative acceptance inputs for R1-R6. Integrated owners exercise real boundaries."""

from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Job, JobState, Receipt, SubmissionState
from llm_recipes.domain.contracts import Problem, Review, Step


@pytest.fixture
def approval() -> Review:
    return Review("store-a", "install", "strata", (Step("build", "image"),), claims=("gpu:a",))


@pytest.mark.parametrize(
    ("key", "expected", "changed"),
    [
        ("database_inode", 25, 26),
        ("endpoint_service", "one", "two"),
        ("schema_writer", 1, 2),
        ("bundle_sha256", "a" * 64, "b" * 64),
    ],
)
def test_approval_rejects_changed_identity_before_effect(
    approval: Review, key: str, expected: str | int, changed: str | int
) -> None:
    previous = replace(approval, facts=((key, expected),))
    current = replace(approval, facts=((key, changed),))

    with pytest.raises(Problem, match="Review changed"):
        current.require("store-a", previous.digest)


def test_resume_is_not_inferred_from_queued_status(approval: Review) -> None:
    job = Job("j", approval, JobState.QUEUED, 1)

    assert "resume_queued" not in job.actions


def test_receipt_preserves_identity_without_job_link_after_clear(approval: Review) -> None:
    receipt = Receipt("store-a", "submission", approval.digest, "j", 10, "succeeded", True)

    assert receipt.state == SubmissionState.CLEARED
    assert receipt.job_id == "j"
    assert receipt.detail_id is None


def test_job_retains_claims_when_cancellation_is_uncertain() -> None:
    assert not JobState.UNCERTAIN.terminal
    assert not JobState.CANCELLING.terminal
