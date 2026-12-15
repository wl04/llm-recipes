"""Only terminal jobs with an exact ownership proof may lose history."""

import os
import sys
from collections.abc import Callable
from pathlib import Path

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
from preparation_jobs import PreparationSelection, ProcessIdentity, create_job, open_job, read_job
from preparation_recovery import iter_jobs
from preparation_runner import run_stage, run_waited_command
from runtime_build_jobs import BuildScope, read_successful_runtime_build, run_runtime_build
from test_job_cleanup import _pinned_record, _selected_build, _unmounted
from test_preparation_jobs import selection as selection
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout

_COMMAND = (sys.executable, "-c", "print('stage log')")


def _finished(prefix: Path, selection: PreparationSelection) -> tuple[CleanupSelection, Path]:
    with create_job(prefix, selection, ("download", "convert")) as job:
        for name in ("download", "convert"):
            run_stage(
                job,
                name,
                _COMMAND,
                verify=lambda: None,
                confirm_stopped=lambda: None,
                guards=(job.writer,),
            )
    key = JobKey("preparation", prefix, None, job.record.identifier)
    return CleanupSelection(key), job.directory


def test_clear_history_removes_only_reviewed_preparation_records_and_logs(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    selected, directory = _finished(prefix, selection)
    other, retained = _finished(prefix, selection)
    sizes = sum(path.stat().st_size for path in directory.iterdir())

    review = review_job_cleanup(prefix, (selected, selected), "history")

    assert review.bytes == sizes
    assert (directory / "download.log").read_text() == "stage log\n"
    assert apply_job_cleanup(review, check_mounts=_unmounted) == ()
    assert not directory.exists()
    assert [job.identifier for _, job in iter_jobs(prefix)] == [other.key.identifier]
    assert (retained / "convert.log").is_file()
    assert (prefix / "locks/operations" / f"{selected.key.identifier}.lock").exists()
    assert Path(selection.inputs[0].path).is_file()


def test_clear_history_refuses_active_unreconciled_and_retryable_preparation(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        selected = CleanupSelection(JobKey("preparation", prefix, None, job.record.identifier))
        assert not review_job_cleanup(prefix, (selected,), "history").approvable
        job.begin_stage("download")
        job.fail_stage("download", "uncertain")
        assert not review_job_cleanup(prefix, (selected,), "history").approvable
        job.finish_interrupted(execution_stopped=True, cancelled=True, detail="stopped")

    review = review_job_cleanup(prefix, (selected,), "history")

    assert not review.approvable
    assert "retry" in review.items[0].detail
    assert read_job(job.directory).state == "cancelled"


def test_clear_history_rechecks_preparation_writer_and_files_at_removal(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    selected, directory = _finished(prefix, selection)
    review = review_job_cleanup(prefix, (selected,), "history")

    with (
        open_job(prefix, selected.key.identifier),
        pytest.raises(ValueError, match="review changed"),
    ):
        apply_job_cleanup(review, check_mounts=_unmounted)
    assert pending_job_cleanup(prefix) is None

    def add_unknown(_paths: tuple[Path, Path], _prefix: Path) -> None:
        (directory / "user.txt").write_text("unrelated")

    assert apply_job_cleanup(review, check_mounts=add_unknown)
    assert read_job(directory).state == "completed"
    assert (directory / "user.txt").read_text() == "unrelated"
    assert (directory / "convert.log").exists()


@pytest.mark.parametrize("change", ["modified", "linked", "staging", "legacy"])
def test_clear_history_blocks_unowned_preparation_contents(
    tmp_path: Path, selection: PreparationSelection, change: str
) -> None:
    prefix = tmp_path / "prefix"
    selected, directory = _finished(prefix, selection)
    log = directory / "convert.log"
    if change == "modified":
        log.write_text("user data")
    elif change == "linked":
        (tmp_path / "other").hardlink_to(log)
    elif change == "staging":
        (directory / "staging").mkdir()
    else:
        (directory / "convert.log.json").unlink()

    review = review_job_cleanup(prefix, (selected,), "history")

    assert not review.approvable
    assert log.exists()
    assert read_job(directory).state == "completed"


def test_resume_history_recovers_partial_preparation_deletion_with_record_last(
    tmp_path: Path, selection: PreparationSelection, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    selected, directory = _finished(prefix, selection)
    review = review_job_cleanup(prefix, (selected,), "history")
    unlink = os.unlink

    def interrupt(name: str, *, dir_fd: int) -> None:
        if name == "download.log":
            raise OSError("interrupted")
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        assert apply_job_cleanup(review, check_mounts=_unmounted)

    group = pending_job_cleanup(prefix)
    assert group is not None
    entry = group.targets[0].history_entry
    assert entry is not None
    assert not directory.exists()
    assert (entry.quarantine / "record.json").exists()
    assert not (entry.quarantine / "convert.log").exists()
    assert resume_job_cleanup(prefix, check_mounts=_unmounted) == ()
    assert not entry.quarantine.exists()
    assert pending_job_cleanup(prefix) is None


def test_clear_history_removes_build_log_but_keeps_rollback_and_scratch(
    runtime_checkout: Path,
) -> None:
    scope, plan, pending = approval(runtime_checkout)
    docker = DockerBuild()

    def build(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int | None]:
        docker.run(directory, name, command, record_process, guards, progress)
        return run_waited_command(directory, name, _COMMAND, record_process, guards, progress)

    job = run_runtime_build(scope, pending.identifier, run=build, capture=docker.capture)
    directory = job.attempt_directory(scope)
    selected = CleanupSelection(
        JobKey("build", scope.prefix, scope.checkout, job.identifier), job.attempt
    )
    review = review_job_cleanup(scope.prefix, (selected,), "history")

    assert review.bytes == len(b"stage log\n")
    assert "rollback" in review.items[0].detail
    assert apply_job_cleanup(review, check_mounts=_unmounted) == ()
    assert not (directory / "build.log").exists()
    assert (directory / "build.exit").exists()
    assert (directory / CONTEXT_RECEIPT).is_file()
    assert read_successful_runtime_build(scope, job.identifier) == (plan, job)


def test_clear_history_rejects_unreceipted_build_log(runtime_checkout: Path) -> None:
    selected, job = _selected_build(runtime_checkout)
    prefix = selected.key.prefix
    directory = job.attempt_directory(BuildScope(runtime_checkout, prefix))
    (directory / "build.log").touch(mode=0o600)

    review = review_job_cleanup(prefix, (selected,), "history")

    assert not review.approvable
    assert "ownership" in review.items[0].detail


def test_clear_history_preserves_pinned_logs_and_removes_plain_reuse(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    plain = CleanupSelection(JobKey("pinned-runtime", prefix, None, "a" * 32))
    logged = CleanupSelection(JobKey("pinned-runtime", prefix, None, "b" * 32))
    record = _pinned_record(prefix, plain.key.identifier)
    protected = _pinned_record(prefix, logged.key.identifier)
    run_waited_command(protected.parent, "build", _COMMAND, lambda _: None, (), None)

    review = review_job_cleanup(prefix, (plain, logged), "history")

    assert apply_job_cleanup(review, check_mounts=_unmounted) == ()
    assert not record.exists()
    assert protected.exists()
    assert (protected.parent / "build.log").exists()
