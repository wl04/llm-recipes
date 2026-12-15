import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Progress, Receipt, SubmissionState
from llm_recipes.application.jobs import Worker
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots


@pytest.fixture
def jobs(tmp_path: Path) -> Jobs:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    return Jobs(store)


@pytest.fixture
def review(jobs: Jobs) -> Review:
    return Review(
        jobs.store.identity(),
        "prepare",
        "profile",
        (Step("build", "image"), Step("verify", "model", requires=("image",))),
        claims=("gpu:0000:03:00.0", "image:123"),
    )


def test_recent_includes_all_active_jobs_outside_the_terminal_window(
    jobs: Jobs, review: Review
) -> None:
    history = jobs.admit(review, "completed")
    jobs.cancel(history.job_id, 1)
    active = {
        jobs.admit(replace(review, claims=(f"image:{n}",)), f"queued-{n}").job_id
        for n in range(101)
    }

    observed = jobs.recent()

    assert {job.id for job in observed if not job.state.terminal} == active
    assert observed[-1].id == history.job_id


def _unchanged(review: Review) -> Review:
    return review


def _execute(step: Step, intent: str) -> Options:
    return (("target", step.target), ("intent", intent))


def _race(jobs: Jobs, receipt: Receipt, output: Path) -> str:
    def record(step: Step, intent: str) -> Options:
        with output.open("a") as stream:
            stream.write(step.kind + "\n")
        return _execute(step, intent)

    return Worker(jobs, _unchanged, record).run(receipt.job_id, 1).state


def test_resume_executes_each_effect_once_after_interrupted_spawn(
    jobs: Jobs, review: Review, tmp_path: Path
) -> None:
    receipt = jobs.admit(review, "one")
    output = tmp_path / "effects"
    assert "resume_queued" in jobs.inspect_job(receipt.job_id).actions

    with ProcessPoolExecutor(3, mp_context=multiprocessing.get_context("spawn")) as pool:
        contenders = [pool.submit(_race, jobs, receipt, output) for _ in range(3)]
        results = [future.result(timeout=10) for future in contenders]

    assert JobState.SUCCEEDED in results
    assert output.read_text().splitlines() == ["build", "verify"]
    job = jobs.inspect_job(receipt.job_id)
    assert [step.state for step in job.progress] == ["succeeded", "succeeded"]
    assert job.progress[0].outputs != job.progress[1].outputs


def test_admit_conflicting_gpu_rolls_back_entire_submission(jobs: Jobs, review: Review) -> None:
    original = jobs.admit(review, "one")
    other = replace(review, claims=("image:other", "gpu:0000:03:00.0"))

    with pytest.raises(Problem) as failure:
        jobs.admit(other, "two")

    assert failure.value.reason == Reason.CONFLICT
    assert jobs.inspect_submission("two") is None
    assert jobs.admit(review, "one") == original
    assert jobs.admit(replace(other, claims=("image:other",)), "three").job_id != original.job_id


def test_clear_preserves_submission_and_conflict_after_lost_response(
    jobs: Jobs, review: Review
) -> None:
    receipt = jobs.admit(review, "lost")
    finished = Worker(jobs, _unchanged, _execute).run(receipt.job_id, 1)

    jobs.clear(receipt.job_id, finished.revision)

    confirmed = jobs.inspect_submission("lost")
    assert confirmed is not None
    assert confirmed.state == SubmissionState.CLEARED
    assert confirmed.job_id == receipt.job_id
    assert confirmed.disposition == "succeeded"
    assert jobs.admit(review, "lost") == confirmed
    with pytest.raises(Problem) as failure:
        jobs.admit(replace(review, target="other"), "lost")
    assert failure.value.reason == Reason.CONFLICT
    with pytest.raises(Problem, match="cleared"):
        jobs.inspect_job(receipt.job_id)


def test_worker_refuses_effects_on_material_change(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "changed")
    worker = Worker(jobs, lambda plan: replace(plan, target="different"), _execute)

    with pytest.raises(Problem) as failure:
        worker.run(receipt.job_id, 1)

    assert failure.value.reason == Reason.CHANGED
    assert jobs.inspect_job(receipt.job_id).progress[0].state == "unstarted"


def test_cancel_keeps_reservation_until_external_stop_confirmed(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "start")

    def lost_contact(step: Step, intent: str) -> Options:
        running = jobs.inspect_job(receipt.job_id)
        cancelling = jobs.cancel(running.id, running.revision)
        assert cancelling.state == JobState.CANCELLING
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect external work")

    result = Worker(jobs, _unchanged, lost_contact).run(receipt.job_id, 1)

    assert result.state == JobState.UNCERTAIN
    assert "resume_queued" not in result.actions
    with pytest.raises(Problem):
        jobs.admit(review, "conflict")
    with pytest.raises(Problem):
        jobs.clear(result.id, result.revision)


def test_worker_preserves_verified_step_after_confirmed_failure(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "partial")

    def fail_check(step: Step, intent: str) -> Options:
        if step.kind == "verify":
            raise Problem(Reason.FAILED, "Wrong model")
        return _execute(step, intent)

    job = Worker(jobs, _unchanged, fail_check).run(receipt.job_id, 1)

    assert job.state == JobState.FAILED
    assert [step.state for step in job.progress] == ["succeeded", "failed"]
    assert jobs.admit(review, "another").job_id != job.id


def test_cancel_prevents_delayed_claim_when_worker_never_started(
    jobs: Jobs, review: Review
) -> None:
    receipt = jobs.admit(review, "cancelled")
    jobs.cancel(receipt.job_id, 1)

    job = Worker(jobs, _unchanged, _execute).run(receipt.job_id, 1)

    assert job.state == JobState.CANCELLED
    assert job.progress[0].state == "unstarted"


def test_resume_refuses_claim_loss_even_when_job_is_queued(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "broken")
    with jobs.store.transaction() as db:
        db.execute("DELETE FROM claims WHERE job=?", (receipt.job_id,))

    assert "resume_queued" not in jobs.inspect_job(receipt.job_id).actions
    with pytest.raises(Problem):
        Worker(jobs, _unchanged, _execute).run(receipt.job_id, 1)


def test_submit_returns_spawn_permission_only_once(jobs: Jobs, review: Review) -> None:
    receipt, admitted = jobs.submit(review, "one")

    repeated, spawn = jobs.submit(review, "one")

    assert admitted
    assert not spawn
    assert receipt == repeated
    assert [job.id for job in jobs.recent()] == [receipt.job_id]
    assert repeated.detail_id == receipt.job_id


def test_reconcile_keeps_claim_on_unknown_external_result(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "crash")
    assert jobs.claim(receipt.job_id, 1, "orphan", review.digest)
    intent = jobs.begin(receipt.job_id, "orphan", 0)
    job = jobs.inspect_job(receipt.job_id)

    unresolved = jobs.reconcile(job.id, job.revision, lambda step, token: None)

    assert unresolved.state == JobState.UNCERTAIN
    assert unresolved.progress[0].state == "uncertain"
    with pytest.raises(Problem):
        jobs.admit(review, "unsafe")

    def verified(step: Step, token: str) -> Progress:
        assert token == intent
        assert step.kind == "build"
        return Progress("succeeded", outputs=(("image", "sha256:" + "a" * 64),))

    reconciled = jobs.reconcile(job.id, unresolved.revision, verified)
    assert reconciled.state == JobState.BLOCKED
    assert reconciled.progress[0].state == "succeeded"
    assert reconciled.progress[1].state == "unstarted"
    assert "resume_queued" not in reconciled.actions


def test_reconcile_refuses_live_worker_without_calling_probe(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "live")

    def inspect(step: Step, token: str) -> Options:
        job = jobs.inspect_job(receipt.job_id)
        with pytest.raises(Problem) as failure:
            jobs.reconcile(job.id, job.revision, lambda *_: pytest.fail("Unsafe probe"))
        assert failure.value.reason == Reason.BLOCKED
        return _execute(step, token)

    job = Worker(jobs, _unchanged, inspect).run(receipt.job_id, 1)
    assert job.state == JobState.SUCCEEDED


def test_admit_blocks_competitor_after_running_reservation_loss(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "live")
    assert jobs.claim(receipt.job_id, 1, "owner", review.digest)
    jobs.begin(receipt.job_id, "owner", 0)
    with jobs.store.transaction() as db:
        db.execute("DELETE FROM claims")

    with pytest.raises(Problem):
        jobs.admit(review, "unsafe")
    assert jobs.inspect_submission("unsafe") is None


def test_cancel_retains_claims_when_start_returns_live_receipt(jobs: Jobs, review: Review) -> None:
    plan = replace(review, steps=(Step("start", "a"),))
    receipt = jobs.admit(plan, "start")

    def created(step: Step, token: str) -> Options:
        job = jobs.inspect_job(receipt.job_id)
        jobs.cancel(job.id, job.revision)
        return (("container", "a" * 64),)

    pending = Worker(jobs, _unchanged, created).run(receipt.job_id, 1)
    assert pending.state == JobState.UNCERTAIN
    again = jobs.reconcile(pending.id, pending.revision, lambda *_: None)
    assert again.cancel_requested
    assert again.progress[0].outputs == (("container", "a" * 64),)
    with pytest.raises(Problem):
        jobs.admit(plan, "duplicate")
    confirmed = jobs.reconcile(again.id, again.revision, lambda *_: Progress("cancelled"))
    assert confirmed.state == JobState.CANCELLED


@pytest.mark.parametrize("corruption", ["intent", "counter", "receipt"])
def test_resume_refuses_contradictory_evidence(jobs: Jobs, review: Review, corruption: str) -> None:
    receipt = jobs.admit(review, "damaged")
    with jobs.store.transaction() as db:
        if corruption == "counter":
            db.execute("UPDATE steps SET completed=2 WHERE position=0")
        elif corruption == "intent":
            db.execute("UPDATE steps SET intent='foreign' WHERE position=0")
        else:
            db.execute("UPDATE receipts SET disposition='succeeded'")

    with pytest.raises(Problem):
        Worker(jobs, _unchanged, _execute).run(receipt.job_id, 1)
    with pytest.raises(Problem):
        jobs.admit(review, "conflict")


def test_reconcile_preserves_verified_progress_counters(jobs: Jobs, review: Review) -> None:
    receipt = jobs.admit(review, "started")
    jobs.claim(receipt.job_id, 1, "worker", review.digest)
    jobs.begin(receipt.job_id, "worker", 0)
    job = jobs.inspect_job(receipt.job_id)
    assert "reconcile" in job.actions

    jobs.reconcile(job.id, job.revision, lambda *_: Progress("succeeded", completed=5, total=5))

    progress = Jobs(jobs.store).inspect_job(job.id).progress[0]
    assert (progress.completed, progress.total) == (5, 5)


def test_claim_allows_contender_to_win_while_first_revalidates(jobs: Jobs, review: Review) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    paused, resume = Event(), Event()
    receipt = jobs.admit(review, "racing")

    def revalidate(plan: Review) -> Review:
        paused.set()
        assert resume.wait(5)
        return plan

    with ThreadPoolExecutor(1) as pool:
        delayed = Worker(jobs, revalidate, _execute)
        first = pool.submit(delayed.run, receipt.job_id, 1)
        assert paused.wait(5)
        try:
            second = Worker(jobs, _unchanged, _execute).run(receipt.job_id, 1)
        finally:
            resume.set()
        result = first.result(timeout=5)

    assert second.state == JobState.SUCCEEDED
    assert result == second


@pytest.mark.parametrize("state", ["unknown", "succeeded", "failed", "unstarted"])
def test_reconcile_retains_reservations_when_running_step_state_changes(
    jobs: Jobs, review: Review, state: str
) -> None:
    job_id = jobs.admit(review, "damaged").job_id
    jobs.claim(job_id, 1, "owner", review.digest)
    jobs.begin(job_id, "owner", 0)
    pending = jobs.cancel(job_id, jobs.inspect_job(job_id).revision)
    with jobs.store.transaction() as db:
        db.execute("UPDATE steps SET state=? WHERE position=0", (state,))

    with pytest.raises(Problem):
        jobs.reconcile(job_id, pending.revision, lambda *_: pytest.fail("ambiguous intent"))

    with jobs.store.read() as db:
        assert db.execute("SELECT count(*) FROM claims").fetchone()[0] == 2


def test_cancel_requires_verified_exit_even_after_reported_failure(
    jobs: Jobs, review: Review
) -> None:
    job_id = jobs.admit(review, "interrupted").job_id

    def failed(step: Step, token: str) -> Options:
        jobs.cancel(job_id, jobs.inspect_job(job_id).revision)
        raise Problem(Reason.FAILED, "Readiness failed, container still live")

    job = Worker(jobs, _unchanged, failed).run(job_id, 1)

    assert job.state == JobState.UNCERTAIN
    with pytest.raises(Problem):
        jobs.admit(review, "competing")
    observed = jobs.reconcile(job_id, job.revision, lambda *_: Progress("failed"))
    assert observed.state == JobState.UNCERTAIN
    assert observed.cancel_requested


def test_admit_refuses_lost_job_with_live_receipt(jobs: Jobs, review: Review) -> None:
    job_id = jobs.admit(review, "unresolved").job_id
    jobs.claim(job_id, 1, "owner", review.digest)
    jobs.begin(job_id, "owner", 0)
    with jobs.store.transaction() as db:
        db.execute("DELETE FROM claims")
        db.execute("DELETE FROM jobs")

    with pytest.raises(Problem):
        jobs.admit(review, "competing")

    assert jobs.inspect_submission("competing") is None


def test_finish_rejects_invalid_progress_and_round_trips_final_counters(
    jobs: Jobs, review: Review
) -> None:
    job_id = jobs.admit(review, "counters").job_id
    jobs.claim(job_id, 1, "owner", review.digest)
    intent = jobs.begin(job_id, "owner", 0)
    assert intent
    with pytest.raises(Problem):
        jobs.finish(job_id, "owner", intent, Progress("succeeded", completed=9, total=3))

    jobs.finish(job_id, "owner", intent, Progress("succeeded", completed=3, total=3))

    step = Jobs(jobs.store).inspect_job(job_id).progress[0]
    assert (step.completed, step.total) == (3, 3)


@pytest.mark.parametrize("interruption", ["begin", "crash", "blocked", "during-check", "failure"])
def test_cancel_keeps_prior_live_effect_until_termination_is_verified(
    jobs: Jobs, review: Review, interruption: str
) -> None:
    plan = replace(review, steps=(Step("start", "service"), Step("verify", "service")))
    job_id = jobs.admit(plan, "live").job_id
    jobs.claim(job_id, 1, "worker", plan.digest)
    start = jobs.begin(job_id, "worker", 0)
    assert start
    receipt = Progress("succeeded", outputs=(("container", "a" * 64),))
    job = jobs.finish(job_id, "worker", start, receipt)
    if interruption == "blocked":
        job = jobs.block(job_id, "worker", 1, "Access denied")
    if interruption in ("during-check", "failure"):
        verification = jobs.begin(job_id, "worker", 1)
        assert verification
        if interruption == "during-check":
            jobs.cancel(job_id, jobs.inspect_job(job_id).revision)
            job = jobs.finish(job_id, "worker", verification, Progress("cancelled"))
        else:
            job = jobs.finish(job_id, "worker", verification, Progress("failed"))
    else:
        job = jobs.cancel(job_id, job.revision)
    if interruption == "begin":
        assert jobs.begin(job_id, "worker", 1) is None
        job = jobs.inspect_job(job_id)

    unresolved = Jobs(jobs.store).reconcile(job_id, job.revision, lambda *_: None)

    assert unresolved.state == JobState.UNCERTAIN
    assert unresolved.progress[0] == receipt
    with pytest.raises(Problem):
        jobs.admit(plan, "competitor")

    def stopped(step: Step, token: str) -> Progress:
        assert step.kind == "start"
        assert token == start
        return Progress("cancelled")

    final = jobs.reconcile(job_id, unresolved.revision, stopped)
    assert final.state == (JobState.FAILED if interruption == "failure" else JobState.CANCELLED)
    assert jobs.admit(plan, "competitor").job_id != job_id


def test_worker_returns_winning_state_when_effect_changes_material_facts(
    jobs: Jobs, review: Review
) -> None:
    job_id = jobs.admit(review, "race").job_id

    def changed(plan: Review) -> Review:
        Worker(jobs, _unchanged, _execute).run(job_id, 1)
        return replace(plan, steps=())

    observed = Worker(jobs, changed, _execute).run(job_id, 1)

    assert observed.state == JobState.SUCCEEDED
