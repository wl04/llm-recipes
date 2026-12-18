import multiprocessing
import os
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Never
from unittest.mock import Mock

import pytest

from llm_recipes.application.jobs.recovery import Attempt, Recovery, RecoveryState
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.database.submissions import AttemptJournal
from llm_recipes.infrastructure.paths import Roots


def _store(tmp_path: Path) -> Store:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    return store


def _review(store: Store) -> Review:
    return Review(store.identity(), "prepare", "Private target", (Step("build", "image"),))


def _interrupted_sender(store: Store, review: Review, commit: bool, signal: Connection) -> None:
    jobs = Jobs(store)
    recovery = Recovery(AttemptJournal(store), jobs)
    attempt = Attempt.from_review((review.store, "prepare", review.target), review, "original")

    def interrupted(approved: Review, key: str) -> Never:
        if commit:
            jobs.admit(approved, key)
        signal.send("ready")
        if signal.poll(10):
            signal.recv()
        os._exit(17)

    recovery.send(attempt, review, interrupted)


@pytest.mark.parametrize("commit", [False, True])
def test_check_recovers_exact_admission_outcome_after_sender_process_exits(
    tmp_path: Path, commit: bool
) -> None:
    store = _store(tmp_path)
    review = _review(store)
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe()
    process = ctx.Process(target=_interrupted_sender, args=(store, review, commit, sender))
    process.start()
    sender.close()
    jobs = Jobs(store)
    recovery = Recovery(AttemptJournal(store), jobs)
    try:
        assert receiver.poll(10)
        assert receiver.recv() == "ready"
        (entry,) = recovery.entries(review.store)
        assert entry.submission_id == "original"
        if not commit:
            assert recovery.check(entry).state == RecoveryState.SENDING
        receiver.send("exit")
        process.join(10)
        assert process.exitcode == 17
    finally:
        receiver.close()
        if process.is_alive():
            process.kill()
            process.join(10)
        process.close()

    reopened = Recovery(AttemptJournal(store), Jobs(store))
    (entry,) = reopened.entries(review.store)
    before = jobs.recent()
    result = reopened.check(entry)

    if commit:
        assert result.state == RecoveryState.ADMITTED
        assert result.receipt == jobs.inspect_submission("original")
        assert len(before) == 1
    else:
        assert result.state == RecoveryState.ABSENT
        assert result.receipt is None
        assert not before
    assert jobs.recent() == before
    assert reopened.entries(review.store) == (entry,)


def test_history_finds_exact_jobs_beyond_recent_limit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    jobs = Jobs(store)
    review = replace(_review(store), target="Duplicate target")
    receipts = []
    for index in range(102):
        receipt = jobs.admit(review, f"attempt-{index}")
        jobs.cancel(receipt.job_id, 1)
        receipts.append(receipt)
    oldest = receipts[0]
    assert oldest.job_id not in {item.id for item in jobs.recent()}

    reopened = Jobs(store)
    page = reopened.search_history(review.store, "DUPLICATE TARGET", limit=7)
    found = [item.id for item in page.jobs]
    while page.next_cursor is not None:
        page = reopened.search_history(
            review.store, "DUPLICATE TARGET", after=page.next_cursor, limit=7
        )
        assert len(page.jobs) <= 7
        found.extend(item.id for item in page.jobs)
    exact = reopened.search_history(review.store, oldest.job_id)

    assert len(found) == len(set(found)) == 102
    assert set(found) == {receipt.job_id for receipt in receipts}
    assert exact.jobs == (reopened.inspect_job(oldest.job_id),)
    recorded = reopened.inspect_submission(oldest.submission_id)
    assert recorded is not None
    assert recorded.job_id == oldest.job_id


def test_check_refuses_wrong_scope_and_unreadable_registered_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    jobs = Jobs(store)
    recovery = Recovery(AttemptJournal(store), jobs)
    review = _review(store)
    attempt = Attempt.from_review((review.store, "prepare", review.target), review, "original")
    recovery.send(attempt, review, jobs.admit)
    hidden = store.path.with_suffix(".missing")

    wrong = recovery.check(replace(attempt, store="other-store"))
    store.path.rename(hidden)
    try:
        inaccessible = recovery.check(attempt)
    finally:
        hidden.rename(store.path)
    restored = recovery.check(attempt)

    assert wrong.state == RecoveryState.WRONG_STORE
    assert wrong.receipt is None
    assert inaccessible.state == RecoveryState.INACCESSIBLE
    assert inaccessible.receipt is None
    assert restored.state == RecoveryState.ADMITTED
    assert len(jobs.recent()) == 1


def test_send_refuses_new_key_until_original_absence_is_resolved(tmp_path: Path) -> None:
    store = _store(tmp_path)
    jobs = Jobs(store)
    review = _review(store)
    intent = (review.store, "prepare", review.target)
    recovery = Recovery(AttemptJournal(store), jobs)
    original = Attempt.from_review(intent, review, "original")
    second = Attempt.from_review(intent, review, "second")
    interrupted = Mock(side_effect=Problem(Reason.UNCERTAIN, "Response lost"))
    with pytest.raises(Problem, match="Response lost"):
        recovery.send(original, review, interrupted)

    with pytest.raises(Problem, match="Check the original"):
        recovery.send(second, review, jobs.admit)
    assert recovery.check(original).state == RecoveryState.ABSENT
    assert recovery.lookup(review.store, "second").state == RecoveryState.NO_RECEIPT
    assert not jobs.recent()
    admitted = recovery.send(original, review, jobs.admit, repeat=True)

    assert admitted == jobs.inspect_submission("original")
    assert jobs.inspect_submission("second") is None
    assert len(jobs.recent()) == 1


def test_repeat_returns_cleared_receipt_without_calling_admission(tmp_path: Path) -> None:
    store = _store(tmp_path)
    jobs = Jobs(store)
    review = _review(store)
    recovery = Recovery(AttemptJournal(store), jobs)
    attempt = Attempt.from_review((review.store, "prepare", review.target), review, "original")
    receipt = jobs.admit(review, attempt.submission_id)
    recovery.send(attempt, review, jobs.admit)
    terminal = jobs.cancel(receipt.job_id, 1)
    jobs.clear(terminal.id, terminal.revision)
    approve = Mock(side_effect=AssertionError("Unexpected repeated admission"))

    result = recovery.check(attempt)
    prior = recovery.send(attempt, review, approve, repeat=True)

    assert result.state == RecoveryState.CLEARED
    assert result.job is None
    assert result.receipt == jobs.inspect_submission("original") == prior
    approve.assert_not_called()
    assert not jobs.recent()


@pytest.mark.parametrize("admitted", [False, True])
def test_check_revalidates_absence_after_another_client_dismisses_handle(
    tmp_path: Path, admitted: bool
) -> None:
    store = _store(tmp_path)
    jobs = Jobs(store)
    first = Recovery(AttemptJournal(store), jobs)
    second = Recovery(AttemptJournal(store), Jobs(store))
    review = _review(store)
    attempt = Attempt.from_review((review.store, "prepare", review.target), review, "original")
    with first.attempts.sending(attempt, repeat=False):
        pass
    assert first.check(attempt).state == RecoveryState.ABSENT

    if admitted:
        receipt = second.send(attempt, review, jobs.admit, repeat=True)
        second.acknowledge(attempt)
    else:
        receipt = None
        second.abandon_absent(attempt)
    approve = Mock(side_effect=AssertionError("Unexpected admission"))
    with pytest.raises(Problem):
        first.abandon_absent(attempt)
    with pytest.raises(Problem):
        first.send(attempt, review, approve, repeat=True)
    result = first.check(attempt)

    assert result.state == (RecoveryState.ADMITTED if admitted else RecoveryState.STALE)
    assert result.receipt == receipt
    approve.assert_not_called()
