from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Job, JobState, Receipt
from llm_recipes.application.jobs import Admission
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots


@pytest.fixture
def jobs(tmp_path: Path) -> Jobs:
    store = Store(Roots.resolve(), tmp_path / "fixed")
    store.initialize()
    return Jobs(store)


def test_approve_preserves_queued_receipt_on_failed_spawn(jobs: Jobs) -> None:
    review = Review(jobs.store.identity(), "install", "bundle", (Step("build", "sha"),))

    def fail(job_id: str, revision: int) -> None:
        raise FileNotFoundError

    service = Admission(jobs, lambda plan, _: plan, fail)
    receipt = service.approve(review, "request")

    assert isinstance(receipt, Receipt)
    job = jobs.inspect_job(receipt.job_id)
    assert job.state == JobState.QUEUED
    assert "resume_queued" in job.actions
    launches: list[tuple[str, int]] = []
    other = replace(service, spawn=lambda key, rev: launches.append((key, rev)))
    other.resume(receipt.job_id, job.revision)
    assert launches == [(receipt.job_id, job.revision)]


def test_approve_returns_existing_receipt_before_observing_changed_inputs(jobs: Jobs) -> None:
    review = Review(jobs.store.identity(), "install", "bundle", (Step("build", "sha"),))
    original = jobs.admit(review, "lost")
    service = Admission(
        jobs, lambda *_: pytest.fail("replanned"), lambda *_: pytest.fail("spawned")
    )

    assert service.approve(review, "lost") == original
    with pytest.raises(Problem) as failure:
        service.approve(replace(review, target="different"), "lost")
    assert failure.value.reason == Reason.CONFLICT


def test_approve_returns_changed_plan_without_job_or_spawn(jobs: Jobs) -> None:
    review = Review(jobs.store.identity(), "install", "bundle", (Step("build", "sha"),))
    revised = replace(review, target="another")
    service = Admission(jobs, lambda *_: revised, lambda *_: pytest.fail("spawned"))

    assert service.approve(review, "one") == revised
    assert jobs.inspect_submission("one") is None
    assert jobs.recent() == ()


@pytest.mark.parametrize("error", [True, False])
def test_approve_returns_concurrent_receipt_when_revalidation_changes(
    jobs: Jobs, error: bool
) -> None:
    review = Review(jobs.store.identity(), "install", "bundle", (Step("build", "sha"),))

    def changed(plan: Review, _job: Job | None) -> Review:
        jobs.admit(review, "same")
        if error:
            raise Problem(Reason.CHANGED, "Installed")
        return replace(plan, steps=())

    result = Admission(jobs, changed, lambda *_: pytest.fail("spawned")).approve(review, "same")

    assert result == jobs.inspect_submission("same")
