from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Job, JobState, Progress, Request
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.models.importing import IMPORT, REGISTER, TRANSFER
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.tui.workspaces.jobs.commands import eligible


@pytest.fixture
def jobs(tmp_path: Path) -> Jobs:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    return Jobs(store)


@pytest.fixture
def review(jobs: Jobs, tmp_path: Path) -> Review:
    sources = (tmp_path / "source-one.gguf", tmp_path / "source-two.gguf")
    for source in sources:
        source.write_bytes(b"GGUF")
    destination = tmp_path / "library"
    destination.mkdir()
    transfers = tuple(
        Step(TRANSFER, str(destination / source.name), (("source", str(source)),), size=4)
        for source in sources
    )
    return Review(
        jobs.store.identity(),
        IMPORT,
        str(sources[0]),
        (*transfers, Step(REGISTER, str(destination))),
        claims=(f"path:{destination}",),
    )


def _unexpected_plan(_request: Request) -> Review:
    pytest.fail("Reconciliation or continuation replanned the original review")


def _unexpected_effect(_step: Step, _intent: str) -> Options:
    pytest.fail("Unexpected effect dispatch")


def _interrupted(jobs: Jobs, review: Review) -> tuple[Job, str]:
    receipt = jobs.admit(review, "import")
    assert jobs.claim(receipt.job_id, 1, "interrupted", review.digest)
    intent = jobs.begin(receipt.job_id, "interrupted", 0)
    assert intent is not None
    return jobs.inspect_job(receipt.job_id), intent


def _place(step: Step) -> Options:
    destination = Path(step.target)
    Path(str(dict(step.inputs)["source"])).rename(destination)
    return (("inode", destination.stat().st_ino),)


def test_resume_completes_exact_remainder_when_first_shard_was_recovered(
    jobs: Jobs, review: Review
) -> None:
    interrupted, intent = _interrupted(jobs, review)
    first, second, register = review.steps
    publication = _place(first)
    dispatched: list[Step] = []
    spawned: list[tuple[str, int]] = []
    verified: list[Job] = []

    def recover(step: Step, token: str) -> Options:
        assert (step, token) == (first, intent)
        assert ("inode", Path(step.target).stat().st_ino) in publication
        return publication

    def verify(job: Job) -> None:
        assert job.review == review
        assert job.progress[0].outputs == publication
        assert Path(str(dict(second.inputs)["source"])).is_file()
        verified.append(job)

    def perform(step: Step, _token: str) -> Options:
        assert verified
        dispatched.append(step)
        return _place(step) if step.kind == TRANSFER else (("registered", True),)

    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda key, rev: spawned.append((key, rev)),
        perform,
        recover,
        verify_import=verify,
    )

    blocked = controls.reconcile(interrupted.id, interrupted.revision)
    assert blocked.state == JobState.BLOCKED
    assert eligible(blocked, True) == ("resume_queued", "cancel")
    assert not spawned
    queued = controls.resume(blocked.id, blocked.revision)
    assert queued.state == JobState.QUEUED
    assert queued.started_at == interrupted.started_at
    assert queued.progress == blocked.progress
    assert spawned == [(queued.id, queued.revision)]
    assert not dispatched
    with pytest.raises(Problem) as failure:
        jobs.admit(review, "conflicting")
    assert failure.value.reason == Reason.CONFLICT
    verified.clear()
    completed = controls.run(queued.id, queued.revision)

    assert completed.id == interrupted.id
    assert completed.started_at == interrupted.started_at
    assert completed.review.digest == review.digest
    assert completed.state == JobState.SUCCEEDED
    assert completed.progress[0] == blocked.progress[0]
    assert dispatched == [second, register]
    assert ("inode", Path(first.target).stat().st_ino) in publication
    receipt = jobs.inspect_submission("import")
    assert receipt is not None
    assert (receipt.job_id, receipt.digest, receipt.disposition) == (
        completed.id,
        review.digest,
        JobState.SUCCEEDED,
    )


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_reconcile_resets_unpublished_import_when_continuation_is_allowed(
    jobs: Jobs, review: Review, cancel_requested: bool
) -> None:
    interrupted, intent = _interrupted(jobs, review)
    first = review.steps[0]
    jobs.record_import_stage(intent, first, (1, 2, 4, 5, 6), (1, 9))
    jobs.report_import(intent, first, 2)
    interrupted = jobs.inspect_job(interrupted.id)
    if cancel_requested:
        interrupted = jobs.cancel(interrupted.id, interrupted.revision)

    def recover(step: Step, token: str) -> Options:
        assert (step, token) == (first, intent)
        raise Problem(Reason.MISSING, "Publication did not occur")

    def perform(step: Step, token: str) -> Options:
        assert token != intent
        return _place(step) if step.kind == TRANSFER else (("registered", True),)

    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda *_: None,
        perform,
        recover,
        verify_import=lambda _: None,
    )

    result = controls.reconcile(interrupted.id, interrupted.revision)

    if cancel_requested:
        assert result.state == JobState.CANCELLED
        assert result.progress[0].state == "cancelled"
        assert not eligible(result, True)
    else:
        assert result.state == JobState.BLOCKED
        assert result.progress[0] == Progress("unstarted")
        queued = controls.resume(result.id, result.revision)
        completed = controls.run(queued.id, queued.revision)
        assert completed.state == JobState.SUCCEEDED


@pytest.mark.parametrize("reason", [Reason.CHANGED, Reason.DENIED, Reason.UNAVAILABLE])
def test_reconcile_retains_uncertain_import_when_no_proof_is_available(
    jobs: Jobs, review: Review, reason: Reason
) -> None:
    interrupted, _ = _interrupted(jobs, review)

    def recover(_step: Step, _intent: str) -> Options:
        raise Problem(reason, "Publication could not be verified")

    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda *_: None,
        _unexpected_effect,
        recover,
    )

    result = controls.reconcile(interrupted.id, interrupted.revision)

    assert result.state == JobState.UNCERTAIN
    assert eligible(result, True) == ("reconcile",)


def test_resume_preserves_legacy_block_when_reconciled_operation_is_not_an_import(
    jobs: Jobs, review: Review
) -> None:
    legacy = replace(review, operation="legacy", steps=(Step("one", "a"), Step("two", "b")))
    interrupted, _ = _interrupted(jobs, legacy)
    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda *_: pytest.fail("Legacy job spawned"),
        _unexpected_effect,
        lambda *_: (("verified", True),),
    )
    blocked = controls.reconcile(interrupted.id, interrupted.revision)

    result = controls.resume(blocked.id, blocked.revision)

    assert result == blocked
    assert result.state == JobState.BLOCKED
    assert eligible(result, True) == ("cancel",)


@pytest.mark.parametrize("verify", [None, Reason.CHANGED])
def test_run_refuses_dispatch_when_resumed_import_preflight_cannot_verify(
    jobs: Jobs, review: Review, verify: Reason | None
) -> None:
    interrupted, _ = _interrupted(jobs, review)

    def recover(_step: Step, _intent: str) -> Options:
        raise Problem(Reason.MISSING, "Publication did not occur")

    def reject(_job: Job) -> None:
        assert verify is not None
        raise Problem(verify, "Remaining source changed")

    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda *_: None,
        _unexpected_effect,
        recover,
        verify_import=lambda _: None,
    )
    blocked = controls.reconcile(interrupted.id, interrupted.revision)
    queued = controls.resume(blocked.id, blocked.revision)
    worker = replace(controls, verify_import=None if verify is None else reject)

    with pytest.raises(Problem) as failure:
        worker.run(queued.id, queued.revision)

    assert failure.value.reason == (verify or Reason.UNSUPPORTED)
    assert jobs.inspect_job(queued.id) == queued


def test_record_import_publication_extends_exact_stage_after_cancel_requested(
    jobs: Jobs, review: Review
) -> None:
    interrupted, intent = _interrupted(jobs, review)
    step = review.steps[0]
    staged = (1, 2, 4, 5, 6)
    published = (1, 2, 4, 5, 7)
    jobs.record_import_stage(intent, step, staged, (1, 9))
    cancelling = jobs.cancel(interrupted.id, jobs.inspect_job(interrupted.id).revision)

    jobs.record_import_publication(intent, step, published)

    assert jobs.import_evidence(intent) == (
        ("stage", canonical(staged)),
        ("directory", canonical((1, 9))),
        ("published", canonical(published)),
    )
    assert jobs.inspect_job(interrupted.id).state == cancelling.state == JobState.CANCELLING


@pytest.mark.parametrize("invalid", ["no_stage", "wrong_identity", "different_step", "reused"])
def test_record_import_publication_preserves_journal_when_evidence_does_not_match(
    jobs: Jobs, review: Review, invalid: str
) -> None:
    interrupted, intent = _interrupted(jobs, review)
    step = review.steps[0]
    original_step = step
    staged = (1, 2, 4, 5, 6)
    published = (1, 2, 4, 5, 7)
    if invalid != "no_stage":
        jobs.record_import_stage(intent, step, staged, (1, 9))
    if invalid == "wrong_identity":
        published = (1, 3, 4, 5, 7)
    if invalid == "different_step":
        step = replace(step, size=5)
    if invalid == "reused":
        jobs.record_import_publication(intent, original_step, published)
    before = jobs.inspect_job(interrupted.id)

    with pytest.raises(Problem):
        jobs.record_import_publication(intent, step, published)

    assert jobs.inspect_job(interrupted.id) == before


def test_finish_preserves_published_import_receipt_when_cancellation_won(
    jobs: Jobs, review: Review
) -> None:
    interrupted, intent = _interrupted(jobs, review)
    step = review.steps[0]
    staged = (1, 2, 4, 5, 6)
    published = (1, 2, 4, 5, 7)
    jobs.record_import_stage(intent, step, staged, (1, 9))
    jobs.record_import_publication(intent, step, published)
    latest = jobs.inspect_job(interrupted.id)
    jobs.cancel(latest.id, latest.revision)

    result = jobs.finish(
        latest.id,
        "interrupted",
        intent,
        Progress("succeeded", outputs=(("stamp", canonical(published)),)),
    )

    assert result.state == JobState.UNCERTAIN
    assert jobs.import_evidence(intent) == (
        ("stage", canonical(staged)),
        ("directory", canonical((1, 9))),
        ("published", canonical(published)),
    )


def test_resume_refuses_continuation_while_previous_worker_holds_lock(
    jobs: Jobs, review: Review
) -> None:
    interrupted, _ = _interrupted(jobs, review)
    controls = Controls(
        review.store,
        True,
        jobs,
        _unexpected_plan,
        lambda *_: None,
        _unexpected_effect,
        lambda *_: (("verified", True),),
        verify_import=lambda _: None,
    )
    blocked = controls.reconcile(interrupted.id, interrupted.revision)

    with jobs.worker_lock(blocked.id) as acquired:
        assert acquired
        with pytest.raises(Problem) as failure:
            controls.resume(blocked.id, blocked.revision)

    assert failure.value.reason == Reason.BLOCKED
    assert jobs.inspect_job(blocked.id) == blocked
