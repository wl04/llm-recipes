"""Removal exclusion and terminal history use the real SQLite journal."""

from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Progress
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots


@pytest.fixture
def jobs(tmp_path: Path) -> Jobs:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    return Jobs(store)


def work(jobs: Jobs) -> Review:
    return Review(jobs.store.identity(), "prepare", "other", (Step("build", "elsewhere"),))


def plan(jobs: Jobs) -> Review:
    catalog = Catalog(jobs.store, jobs.store.identity())
    item = Resource("m", Kind.MODEL, "Local", "{}")
    catalog.publish((item,))
    return Review(
        catalog.identity,
        "cleanup",
        "forget",
        (Step("cleanup", item.id, (("kind", "model"), ("fingerprint", item.fingerprint))),),
        claims=("maintenance:cleanup",),
    )


@pytest.mark.parametrize("uncertain", [True, False])
def test_admit_refuses_cleanup_while_other_work_needs_its_inputs(
    jobs: Jobs, uncertain: bool
) -> None:
    removal = plan(jobs)
    review = work(jobs)
    active, _ = jobs.submit(review, "active")
    if uncertain:
        assert jobs.claim(active.job_id, 1, "worker", review.digest)
        intent = jobs.begin(active.job_id, "worker", 0)
        assert intent
        jobs.finish(active.job_id, "worker", intent, Progress("uncertain"))

    with pytest.raises(Problem) as blocked:
        jobs.submit(removal, "remove")

    assert blocked.value.reason == Reason.CONFLICT
    assert jobs.inspect_submission("remove") is None


@pytest.mark.parametrize("uncertain", [True, False])
def test_removal_excludes_admission_and_references_across_restart(
    jobs: Jobs, uncertain: bool
) -> None:
    review = plan(jobs)
    receipt, _ = jobs.submit(review, "remove")
    if uncertain:
        assert jobs.claim(receipt.job_id, 1, "worker", review.digest)
        intent = jobs.begin(receipt.job_id, "worker", 0)
        assert intent
        jobs.finish(receipt.job_id, "worker", intent, Progress("uncertain"))
    reopened = Jobs(Store(jobs.store.roots, jobs.store.authority))
    catalog = Catalog(reopened.store, review.store)
    consumer = Resource("p", Kind.PROFILE, "Shared", "{}", (("model", "m"),))

    with pytest.raises(Problem) as conflict:
        reopened.submit(work(reopened), "other")
    with pytest.raises(Problem) as changed:
        catalog.save_profile(consumer)
    with pytest.raises(Problem):
        catalog.publish((consumer,))

    assert conflict.value.reason == changed.value.reason == Reason.CONFLICT
    assert not catalog.consumers("m")
    assert reopened.inspect_submission("other") is None
    assert reopened.submit(review, "remove")[1] is False
    if not uncertain:
        reopened.cancel(receipt.job_id, 1)
        catalog.save_profile(consumer)
        assert reopened.submit(work(reopened), "other")[1]


def test_admit_rechecks_new_references_in_the_reservation_transaction(jobs: Jobs) -> None:
    review = plan(jobs)
    catalog = Catalog(jobs.store, review.store)
    catalog.save_profile(Resource("p", Kind.PROFILE, "New", "{}", (("model", "m"),)))

    with pytest.raises(Problem) as stale:
        jobs.submit(review, "remove")

    assert stale.value.reason == Reason.CHANGED
    assert jobs.inspect_submission("remove") is None
    assert catalog.get("m").label == "Local"


def test_admit_requires_exact_cleanup_reservation_and_record(jobs: Jobs) -> None:
    review = plan(jobs)

    with pytest.raises(Problem):
        jobs.submit(replace(review, claims=()), "unguarded")
    with pytest.raises(Problem):
        jobs.submit(replace(review, steps=(Step("cleanup", "m"),)), "unbound")

    assert not jobs.recent()


def test_history_expires_only_terminal_detail_and_retains_idempotency(
    jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("llm_recipes.infrastructure.database.jobs.HISTORY_LIMIT", 2, raising=False)
    review = work(jobs)
    active, _ = jobs.submit(review, "pending")
    oldest, _ = jobs.submit(review, "first")
    jobs.cancel(oldest.job_id, 1)
    for name in ("second", "third"):
        receipt, _ = jobs.submit(review, name)
        jobs.cancel(receipt.job_id, 1)

    visible = jobs.recent()
    prior, created = jobs.submit(review, "first")

    assert len(visible) == 3
    assert visible[0].id == active.job_id
    assert all(item.state == JobState.CANCELLED for item in visible[1:])
    assert not created
    assert prior.history_cleared
    assert prior.job_id == oldest.job_id
    with pytest.raises(Problem) as changed:
        jobs.submit(replace(review, target="different"), "first")
    assert changed.value.reason == Reason.CONFLICT


def test_publish_refuses_orphaned_cleanup_journal_after_reservation_loss(jobs: Jobs) -> None:
    review = plan(jobs)
    receipt, _ = jobs.submit(review, "remove")
    with jobs.store.transaction(journal=True) as db:
        db.execute("DELETE FROM claims WHERE job=?", (receipt.job_id,))
    catalog = Catalog(jobs.store, review.store)

    with pytest.raises(Problem) as error:
        catalog.publish((Resource("late", Kind.MODEL, "New reference", "{}"),))

    assert error.value.reason == Reason.UNCERTAIN
