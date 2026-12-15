"""Job cleanup keeps reviewed copies separate from durable dependency evidence."""

import json
import os
from dataclasses import asdict
from pathlib import Path

import job_cleanup
import pytest
from build_scratch import CONTEXT_RECEIPT
from job_cleanup import (
    CleanupSelection,
    JobKey,
    apply_job_cleanup,
    pending_job_cleanup,
    resume_job_cleanup,
    review_job_cleanup,
)
from lifecycle_locks import file_guard
from paths import create_managed_directory
from pinned_runtime_jobs import JOB_DIRECTORY, PinnedJob, list_pinned_jobs
from runtime_build_jobs import (
    BuildJob,
    BuildScope,
    read_successful_runtime_build,
    run_runtime_build,
)
from test_build_scratch_cleanup import private_build_context_modes as private_build_context_modes
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout


def _selected_build(checkout: Path, *, exit_code: int = 0) -> tuple[CleanupSelection, BuildJob]:
    scope, _, build = approval(checkout)
    docker = DockerBuild(exit_code=exit_code)
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    return CleanupSelection(
        JobKey("build", scope.prefix, scope.checkout, job.identifier), job.attempt
    ), job


def _unmounted(_paths: tuple[Path, Path], _prefix: Path) -> None:
    pass


def _pinned_record(prefix: Path, identifier: str) -> Path:
    job = PinnedJob(
        identifier,
        str(prefix),
        "strata",
        "test:tag",
        "1" * 64,
        "2" * 64,
        f"unix://{prefix / 'docker.sock'}",
        "daemon",
        "2026-01-01T00:00:00+00:00",
        "available",
        "sha256:" + "3" * 64,
        state="reused",
        image_id="sha256:" + "3" * 64,
    )
    path = prefix / JOB_DIRECTORY / identifier / "record.json"
    create_managed_directory(path.parent)
    (path.parent / ".writer.lock").touch(mode=0o600)
    path.write_text(json.dumps(asdict(job)))
    path.chmod(0o600)
    return path


def test_job_cleanup_removes_reviewed_group_and_preserves_dependency_history(
    runtime_checkout: Path,
) -> None:
    first, job = _selected_build(runtime_checkout)
    assert first.key.checkout is not None

    prefix = first.key.prefix
    scope = BuildScope(first.key.checkout, prefix)
    scratch = job.attempt_directory(scope) / "container"
    pinned = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, pinned.key.identifier)

    review = review_job_cleanup(prefix, (first, pinned, first), "leftovers")
    history = review_job_cleanup(prefix, (first, pinned), "history")
    assert review.bytes > 0
    assert len(review.items) == 2
    assert "rollback" in history.items[0].detail
    assert scratch.is_dir()
    assert record.is_file()

    apply_job_cleanup(review, check_mounts=_unmounted)
    apply_job_cleanup(history, check_mounts=_unmounted)

    assert not scratch.exists()
    assert not record.exists()
    assert (record.parent / ".writer.lock").exists()
    assert list_pinned_jobs(prefix) == ()
    assert read_successful_runtime_build(scope, job.identifier)[1] == job
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_recovers_matching_receipt_and_never_adds_jobs(runtime_checkout: Path) -> None:
    first, job = _selected_build(runtime_checkout)
    prefix = first.key.prefix
    second, _ = _selected_build(runtime_checkout)

    assert first.key.checkout is not None
    assert job.attempt is not None
    scope = BuildScope(first.key.checkout, prefix)
    directory = job.attempt_directory(scope)
    review = review_job_cleanup(prefix, (first, second), "leftovers")

    def deny_second(paths: tuple[Path, Path], _prefix: Path) -> None:
        if paths[0].parent != directory:
            raise ValueError("Stopped container mounts this scratch")

    result = apply_job_cleanup(review, check_mounts=deny_second)
    assert result == (f"{second.key.identifier}: Stopped container mounts this scratch",)
    assert not (directory / "container").exists()
    late, late_job = _selected_build(runtime_checkout)
    assert late not in (first, second)

    assert resume_job_cleanup(prefix, check_mounts=_unmounted) == ()
    assert (late_job.attempt_directory(scope) / "container").exists()
    assert pending_job_cleanup(prefix) is None


@pytest.mark.parametrize("change", ["added-file", "replaced-root", "quarantine"])
def test_skip_pending_job_cleanup_keeps_changed_scratch_only_with_original_root(
    runtime_checkout: Path, change: str
) -> None:
    selection, job = _selected_build(runtime_checkout)
    prefix = selection.key.prefix
    directory = job.attempt_directory(BuildScope(runtime_checkout, prefix))
    context = directory / "container"
    review = review_job_cleanup(prefix, (selection,), "leftovers")

    def busy(_paths: tuple[Path, Path], _prefix: Path) -> None:
        raise ValueError("Scratch is mounted")

    assert apply_job_cleanup(review, check_mounts=busy)
    group = pending_job_cleanup(prefix)
    assert group is not None
    if change == "replaced-root":
        context.rename(directory / "original")
        context.mkdir()
    elif change == "quarantine":
        (directory / f".lifecycle-remove-{job.attempt}-0").mkdir()
    (context / "keep").touch()

    if change == "added-file":
        assert job_cleanup.skip_pending_job_cleanup(group) == (selection,)
        assert pending_job_cleanup(prefix) is None
    else:
        with pytest.raises(ValueError, match=r"Removal entry changed|quarantine already exists"):
            job_cleanup.skip_pending_job_cleanup(group)
        assert pending_job_cleanup(prefix) == group
    assert (context / "keep").exists()


def test_job_cleanup_refuses_changed_attempt_and_protects_missing_ownership(
    runtime_checkout: Path,
) -> None:
    selection, job = _selected_build(runtime_checkout, exit_code=1)
    prefix = selection.key.prefix

    assert selection.key.checkout is not None
    scope = BuildScope(selection.key.checkout, prefix)
    review = review_job_cleanup(prefix, (selection,), "leftovers")
    docker = DockerBuild(exit_code=1)
    retry = run_runtime_build(scope, job.identifier, run=docker.run, capture=docker.capture)

    with pytest.raises(ValueError, match="changed"):
        apply_job_cleanup(review, check_mounts=_unmounted)

    assert (retry.attempt_directory(scope) / "container").exists()
    (retry.attempt_directory(scope) / CONTEXT_RECEIPT).unlink()
    revised = review_job_cleanup(
        prefix, (CleanupSelection(selection.key, retry.attempt),), "leftovers"
    )
    assert "No recorded ownership" in revised.items[0].detail
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_blocks_live_writer_and_pinned_staging(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    review = review_job_cleanup(prefix, (selection,), "history")

    with file_guard(record.parent / ".writer.lock", exclusive=True):
        assert apply_job_cleanup(review, check_mounts=_unmounted)

    (record.parent / "staging").mkdir()
    assert resume_job_cleanup(prefix, check_mounts=_unmounted)
    assert record.exists()
    group = pending_job_cleanup(prefix)
    assert group is not None

    assert job_cleanup.skip_pending_job_cleanup(group) == (selection,)
    assert record.exists()
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_disposal_reports_unknown_savings_without_authorizing_deletion(
    runtime_checkout: Path,
) -> None:
    selection, _ = _selected_build(runtime_checkout)
    review = review_job_cleanup(selection.key.prefix, (selection,), "candidate")

    assert review.unknown_docker_bytes
    assert "ownership" in review.items[0].detail
    assert not review.approvable


def test_job_cleanup_replays_scratch_receipt_after_group_progress_write_fails(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection, job = _selected_build(runtime_checkout, exit_code=2)
    prefix = selection.key.prefix
    assert selection.key.checkout is not None
    scratch = job.attempt_directory(BuildScope(selection.key.checkout, prefix)) / "container"
    review = review_job_cleanup(prefix, (selection,), "leftovers")
    persist = job_cleanup._write_group

    def fail_group_progress(group: job_cleanup.ApprovedCleanup) -> None:
        if group.targets[0].state == "completed":
            raise OSError("Group progress could not be saved")
        persist(group)

    with monkeypatch.context() as patch:
        patch.setattr(job_cleanup, "_write_group", fail_group_progress)
        assert apply_job_cleanup(review, check_mounts=_unmounted)

    assert not scratch.exists()
    group = pending_job_cleanup(prefix)
    assert group is not None
    with pytest.raises(ValueError, match="started"):
        job_cleanup.skip_pending_job_cleanup(group)
    docker = DockerBuild(exit_code=2)
    newer = run_runtime_build(
        BuildScope(selection.key.checkout, prefix), job.identifier, run=docker.run
    )
    assert newer.attempt != job.attempt

    def unexpected_mount_check(_paths: tuple[Path, Path], _prefix: Path) -> None:
        pytest.fail("Recovery must not delete an already retired context")

    assert resume_job_cleanup(prefix, check_mounts=unexpected_mount_check) == ()
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_recovers_pinned_history_from_detachment_before_progress_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    review = review_job_cleanup(prefix, (selection,), "history")
    persist = job_cleanup._write_group

    def fail_detach_progress(group: job_cleanup.ApprovedCleanup) -> None:
        if group.targets[0].state == "detached":
            raise OSError("Detachment progress could not be saved")
        persist(group)

    with monkeypatch.context() as patch:
        patch.setattr(job_cleanup, "_write_group", fail_detach_progress)
        assert apply_job_cleanup(review, check_mounts=_unmounted)

    assert not record.exists()
    group = pending_job_cleanup(prefix)
    assert group is not None
    entry = group.targets[0].history_entry
    assert entry is not None
    assert entry.quarantine.is_file()
    with pytest.raises(ValueError, match="started"):
        job_cleanup.skip_pending_job_cleanup(group)
    assert pending_job_cleanup(prefix) == group

    with pytest.raises(ValueError, match="group changed"):
        resume_job_cleanup(prefix, expected_group="b" * 32, check_mounts=_unmounted)
    assert entry.quarantine.is_file()

    assert (
        resume_job_cleanup(prefix, expected_group=group.identifier, check_mounts=_unmounted) == ()
    )
    assert not entry.quarantine.exists()
    assert pending_job_cleanup(prefix) is None
    assert list_pinned_jobs(prefix) == ()


def test_job_cleanup_replays_the_pinned_marker_after_interrupted_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pinned_runtime_jobs import HISTORY_CLEARED

    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    marker = record.with_name(HISTORY_CLEARED)
    review = review_job_cleanup(prefix, (selection,), "history")
    fsync = os.fsync

    def stop_at_marker(descriptor: int) -> None:
        if marker.exists() and os.path.samestat(os.fstat(descriptor), marker.stat()):
            raise OSError("Interrupted before syncing the history marker")
        fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", stop_at_marker)
        assert apply_job_cleanup(review, check_mounts=_unmounted)
    assert record.exists()
    assert marker.exists()

    assert resume_job_cleanup(prefix, check_mounts=_unmounted) == ()
    assert list_pinned_jobs(prefix) == ()


def test_job_cleanup_keeps_other_prefix_history_with_the_same_job_id(tmp_path: Path) -> None:
    prefix = tmp_path / "first"
    other = tmp_path / "other"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    other_record = _pinned_record(other, selection.key.identifier)

    with pytest.raises(ValueError, match="outside the reviewed installation"):
        review_job_cleanup(other, (selection,), "history")
    apply_job_cleanup(review_job_cleanup(prefix, (selection,), "history"), check_mounts=_unmounted)

    assert not record.exists()
    assert other_record.is_file()
    assert len(list_pinned_jobs(other)) == 1


def test_job_cleanup_refuses_pinned_record_moved_to_a_replacement_directory(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    review = review_job_cleanup(prefix, (selection,), "history")
    directory = record.parent
    retired = directory.rename(directory.with_name("retired"))
    create_managed_directory(directory)
    (retired / record.name).rename(record)

    with pytest.raises(ValueError, match="review changed"):
        apply_job_cleanup(review, check_mounts=_unmounted)

    assert record.is_file()
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_skips_superseded_scratch_without_touching_either_attempt(
    runtime_checkout: Path,
) -> None:
    selection, job = _selected_build(runtime_checkout, exit_code=2)
    prefix = selection.key.prefix
    scope = BuildScope(runtime_checkout, prefix)
    review = review_job_cleanup(prefix, (selection,), "leftovers")

    def busy(_paths: tuple[Path, Path], _prefix: Path) -> None:
        raise ValueError("Scratch is mounted")

    assert apply_job_cleanup(review, check_mounts=busy)
    docker = DockerBuild(exit_code=2)
    newer = run_runtime_build(scope, job.identifier, run=docker.run)

    assert resume_job_cleanup(prefix, check_mounts=busy) == ()

    assert (job.attempt_directory(scope) / "container").is_dir()
    assert (newer.attempt_directory(scope) / "container").is_dir()
    assert pending_job_cleanup(prefix) is None


def test_job_cleanup_keeps_pinned_record_when_replaced_during_mount_checks(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    review = review_job_cleanup(prefix, (selection,), "history")
    replacement = record.read_text().replace("Checking the approved", "Updated the approved")

    def change_record(_paths: tuple[Path, Path], _prefix: Path) -> None:
        record.write_text(replacement)

    result = apply_job_cleanup(review, check_mounts=change_record)

    assert result == (f"{selection.key.identifier}: Pinned record changed; keep its history",)
    assert record.read_text() == replacement


def test_job_cleanup_blocks_replay_of_corrupt_group_before_any_mutation(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    selection = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    record = _pinned_record(prefix, selection.key.identifier)
    review = review_job_cleanup(prefix, (selection,), "history")
    with file_guard(record.parent / ".writer.lock", exclusive=True):
        assert apply_job_cleanup(review, check_mounts=_unmounted)
    journal = prefix / "operations/job-cleanup/approved.json"
    content = journal.read_text().replace('"schema": 1', '"schema": true')
    journal.write_text(content)

    with pytest.raises(ValueError, match="Unreadable approved job cleanup group"):
        resume_job_cleanup(prefix, check_mounts=_unmounted)

    assert record.is_file()
    assert journal.read_text() == content
