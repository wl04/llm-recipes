import json
import os
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from launcher import Recipe
from preparation_jobs import (
    PreparationSelection,
    capture_selection,
    create_job,
    identify_process,
    is_process_current,
    read_job,
    verify_selection,
)


@pytest.fixture
def selection(tmp_path: Path) -> PreparationSelection:
    recipe = Recipe(
        "example",
        tmp_path / "recipes/example",
        "strata",
        tmp_path / "runtimes/strata",
        "strata",
        "strata",
        "sha256:" + "a" * 64,
        8000,
        8192,
        "off",
        "off",
    )
    pin = recipe.directory / "config/models.lock.json"
    pin.parent.mkdir(parents=True)
    pin.write_text('{"model": "pinned"}')
    return capture_selection(
        recipe,
        tmp_path / "models",
        scripts=tmp_path / "scripts",
        inputs=(pin,),
    )


def test_create_job_persists_exact_selection_before_execution(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"

    with create_job(prefix, selection, ("download", "verify")) as job:
        record = read_job(job.directory)

        assert record.state == "pending"
        assert record.selection == selection
        assert record.selection.image == "sha256:" + "a" * 64
        assert record.selection.context == 8192
        assert record.selection.draft == "off"
        assert record.owner.pid == os.getpid()
        assert record.stages[0].state == "pending"
        assert record.stages[0].process is None
        assert job.directory.parent == prefix / "operations/preparation"
        assert (job.directory / "record.json").stat().st_mode & 0o777 == 0o600
        assert not Path(selection.models).exists()


def test_verify_selection_rejects_changed_input_without_mutation(
    selection: PreparationSelection,
) -> None:
    Path(selection.inputs[0].path).write_text('{"model": "different"}')

    with pytest.raises(ValueError, match="changed"):
        verify_selection(selection)

    assert not Path(selection.models).exists()


def test_job_completes_only_after_all_artifact_verifications(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    identity = identify_process(os.getpid())
    assert identity is not None
    verified: list[str] = []

    with create_job(tmp_path / "prefix", selection, ("download", "convert")) as job:
        for name in ("download", "convert"):
            job.begin_stage(name)
            job.record_process(name, identity)
            job.record_exit(name, 0)
            assert read_job(job.directory).state == "running"
            job.verify_stage(name, partial(verified.append, name))
        record = read_job(job.directory)

    assert verified == ["download", "convert"]
    assert record.state == "completed"
    assert all(stage.verified for stage in record.stages)


def test_record_reused_build_keeps_a_verified_image_without_a_fake_exit(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    image_id = "sha256:" + "f" * 64
    with create_job(tmp_path, selection, ("build", "download")) as job:
        assert read_job(job.directory).schema == 1
        assert "reused_image" not in (job.directory / "record.json").read_text()

        job.record_reused_build(image_id, lambda: None)
        record = read_job(job.directory)

    assert record.schema == 2
    build, download = record.stages
    assert build.verified
    assert (build.reused_image, build.process, build.returncode) == (image_id, None, None)
    assert download.state == "pending"


def test_verify_stage_rejects_success_without_exit_evidence(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        job.begin_stage("download")

        with pytest.raises(ValueError, match="exit"):
            job.verify_stage("download", lambda: None)

        assert read_job(job.directory).state == "running"


def test_verify_stage_retains_uncertainty_when_verification_fails(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    def fail() -> None:
        raise ValueError("Artifact verification failed")

    identity = identify_process(os.getpid())
    assert identity is not None
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        job.begin_stage("download")
        job.record_process("download", identity)
        job.record_exit("download", 0)

        with pytest.raises(ValueError, match="Artifact"):
            job.verify_stage("download", fail)
        record = read_job(job.directory)

    assert record.state == "needs-recovery"
    assert not record.stages[0].verified
    assert record.stages[0].returncode == 0


@pytest.mark.parametrize(("stopped", "expected"), [(False, "needs-recovery"), (True, "failed")])
def test_fail_stage_distinguishes_known_failure_from_uncertain_execution(
    tmp_path: Path,
    selection: PreparationSelection,
    stopped: bool,
    expected: str,
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        job.begin_stage("download")

        job.fail_stage("download", "Preparation failed", execution_stopped=stopped)

        assert read_job(job.directory).state == expected


def test_begin_stage_rejects_out_of_order_execution(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download", "convert")) as job:
        with pytest.raises(ValueError, match="order"):
            job.begin_stage("convert")

        assert read_job(job.directory).state == "pending"


def test_create_job_rejects_duplicate_identity_without_overwriting(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        identifier = job.record.identifier
        before = (job.directory / "record.json").read_bytes()

        with (
            pytest.raises(ValueError, match="busy"),
            create_job(prefix, selection, ("download",), identifier=identifier),
        ):
            pytest.fail("Duplicate writer accepted")

        assert (job.directory / "record.json").read_bytes() == before

    with (
        pytest.raises(FileExistsError),
        create_job(prefix, selection, ("download",), identifier=identifier),
    ):
        pytest.fail("Existing job overwritten")


def test_read_job_rejects_tampered_selection(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        path = job.directory / "record.json"
        record = json.loads(path.read_text())
        record["selection"]["image"] = "different:latest"
        path.write_text(json.dumps(record))

        with pytest.raises(ValueError, match="fingerprint"):
            read_job(job.directory)


def test_create_job_rejects_redirected_operation_directory(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    destination = tmp_path / "foreign"
    destination.mkdir()
    (prefix / "operations").symlink_to(destination, target_is_directory=True)

    with (
        pytest.raises(ValueError, match="Redirected"),
        create_job(prefix, selection, ("download",)),
    ):
        pytest.fail("Redirected operation directory accepted")

    assert not list(destination.iterdir())


def test_process_identity_rejects_reused_pid_and_different_boot(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    boot = proc / "sys/kernel/random/boot_id"
    boot.write_text("11111111-1111-1111-1111-111111111111\n")
    process = proc / "123"
    process.mkdir()
    (process / "stat").write_text("123 (name with ) spaces) S " + "0 " * 18 + "456 0\n")
    identity = identify_process(123, proc=proc)
    assert identity is not None
    assert identity.start_ticks == 456

    assert is_process_current(identity, proc=proc)
    assert not is_process_current(replace(identity, start_ticks=455), proc=proc)
    boot.write_text("22222222-2222-2222-2222-222222222222\n")
    assert not is_process_current(identity, proc=proc)
    assert identify_process(456, proc=proc) is None


@pytest.mark.parametrize("directory_failure", [False, True])
def test_journal_blocks_further_writes_after_durability_failure(
    tmp_path: Path,
    selection: PreparationSelection,
    monkeypatch: pytest.MonkeyPatch,
    directory_failure: bool,
) -> None:
    import stat

    original_fsync = os.fsync

    def fail_sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) == directory_failure:
            raise OSError("Simulated storage failure")
        original_fsync(descriptor)

    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_sync)
            with pytest.raises(OSError, match="storage failure"):
                job.begin_stage("download")

        with pytest.raises(ValueError, match="uncertain"):
            job.begin_stage("download")
        assert read_job(job.directory).state in {"pending", "running"}
        assert not list(job.directory.glob(".record-*"))


def test_verify_stage_rejects_input_changes_during_verification(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    def change_input() -> None:
        Path(selection.inputs[0].path).write_text("changed")

    identity = identify_process(os.getpid())
    assert identity is not None
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        job.begin_stage("download")
        job.record_process("download", identity)
        job.record_exit("download", 0)

        with pytest.raises(ValueError, match="changed"):
            job.verify_stage("download", change_input)

        assert read_job(job.directory).state == "needs-recovery"


def test_read_job_rejects_inconsistent_stage_order(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download", "convert")) as job:
        path = job.directory / "record.json"
        raw = json.loads(path.read_text())
        raw["state"] = "running"
        raw["stages"][1]["state"] = "running"
        path.write_text(json.dumps(raw))

        with pytest.raises(ValueError, match="order"):
            read_job(job.directory)


def test_read_job_does_not_create_directories_when_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing/job"

    with pytest.raises(FileNotFoundError):
        read_job(missing)

    assert not missing.parent.exists()


def test_begin_stage_rejects_writes_after_writer_lease_closes(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        directory = job.directory

    with pytest.raises(ValueError, match="closed"):
        job.begin_stage("download")

    assert read_job(directory).state == "pending"


def test_log_path_identifies_stage_without_creating_output(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        log = job.log_path("download")

        assert log == job.directory / "download.log"
        assert not log.exists()
        with pytest.raises(ValueError, match="Unknown"):
            job.log_path("../foreign")


def test_create_job_synchronizes_reused_ancestors_after_bootstrap_failure(
    tmp_path: Path,
    selection: PreparationSelection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stat

    prefix = tmp_path / "prefix"
    original_fsync = os.fsync
    synchronized: set[Path] = set()
    fail_parent = True

    def sync(descriptor: int) -> None:
        nonlocal fail_parent
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            directory = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if directory == tmp_path and fail_parent:
                fail_parent = False
                raise OSError("Simulated bootstrap failure")
            synchronized.add(directory)
        original_fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        with (
            pytest.raises(OSError, match="bootstrap failure"),
            create_job(prefix, selection, ("download",)),
        ):
            pytest.fail("Undurable bootstrap acknowledged")
        assert prefix.is_dir()
        assert tmp_path not in synchronized

        with create_job(prefix, selection, ("download",)) as job:
            assert tmp_path in synchronized
            assert read_job(job.directory).state == "pending"


def test_run_stage_preserves_terminal_session_in_an_isolated_process_group(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    import sys

    from preparation_runner import run_stage

    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        run_stage(
            job,
            "download",
            (sys.executable, "-c", "import os; print(os.getsid(0), os.getpgrp())"),
            verify=lambda: None,
            confirm_stopped=lambda: None,
        )

        session, group = map(int, job.log_path("download").read_text().split())
        assert session == os.getsid(0)
        assert group != os.getpgrp()


def test_run_stage_persists_identity_before_execution_and_streams_plain_log(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    import sys

    from preparation_runner import run_stage

    progress: list[str] = []
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        command = (
            sys.executable,
            "-c",
            "import json, sys; from pathlib import Path; "
            "r = json.loads(Path(sys.argv[1]).read_text()); "
            "assert r['stages'][0]['process']['pid'] > 0; "
            "assert r['stages'][0]['container'] == 'owned-container'; "
            "print('\\x1b[31mprogress\\x1b[0m'); print('done', file=sys.stderr, flush=True)",
            str(job.directory / "record.json"),
        )
        run_stage(
            job,
            "download",
            command,
            verify=lambda: None,
            confirm_stopped=lambda: None,
            progress=progress.append,
            container="owned-container",
        )

        assert read_job(job.directory).state == "completed"
        log = job.log_path("download")
        assert log.stat().st_mode & 0o777 == 0o600
        assert sorted(log.read_text().splitlines()) == ["done", "progress"]
        assert sorted("".join(progress).splitlines()) == ["done", "progress"]


@pytest.mark.parametrize("stopped", [True, False])
def test_run_stage_preserves_child_failure_and_requires_termination_evidence(
    tmp_path: Path,
    selection: PreparationSelection,
    stopped: bool,
) -> None:
    import sys

    from preparation_runner import StageFailed, run_stage

    def confirm_stopped() -> None:
        if not stopped:
            raise ValueError("Container status uncertain")

    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        with pytest.raises(StageFailed, match="23"):
            run_stage(
                job,
                "download",
                (sys.executable, "-c", "raise SystemExit(23)"),
                verify=lambda: pytest.fail("Failed stage verified"),
                confirm_stopped=confirm_stopped,
            )

        record = read_job(job.directory)
        assert record.state == ("failed" if stopped else "needs-recovery")
        assert record.stages[0].returncode == 23


@pytest.mark.parametrize("invalid_marker", [False, True])
def test_run_stage_keeps_guard_when_frontend_stops_observing(
    tmp_path: Path,
    selection: PreparationSelection,
    invalid_marker: bool,
) -> None:
    import sys
    import time

    from lifecycle_locks import file_guard
    from preparation_runner import run_stage

    guard = tmp_path / "guard.lock"
    release = tmp_path / "release"
    helper = (
        "import sys, time; from pathlib import Path; deadline = time.monotonic() + 10\n"
        "while not Path(sys.argv[1]).exists() and time.monotonic() < deadline: time.sleep(0.02)"
    )
    command = (
        sys.executable,
        "-c",
        "import os, subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "print(os.getpid(), flush=True)",
        helper,
        str(release),
    )
    exited_child: list[int] = []

    def stop_observing(message: str) -> None:
        exited_child.append(int(message))
        if invalid_marker:
            (job.directory / "cancel").mkdir()
        raise RuntimeError("Frontend exited")

    try:
        with (
            file_guard(guard, exclusive=True) as descriptor,
            create_job(tmp_path / "prefix", selection, ("download",)) as job,
            pytest.raises(RuntimeError, match="Frontend exited"),
        ):
            run_stage(
                job,
                "download",
                command,
                verify=lambda: None,
                confirm_stopped=lambda: None,
                guards=(descriptor,),
                progress=stop_observing,
            )

        deadline = time.monotonic() + 5
        while identify_process(exited_child[0]) is not None:
            assert time.monotonic() < deadline, "Direct child never exited"
            time.sleep(0.02)
        with pytest.raises(ValueError, match="busy"), file_guard(guard, exclusive=True):
            pytest.fail("Active worker lost guard")
        assert read_job(job.directory).state == "needs-recovery"
    finally:
        release.touch()

    deadline = time.monotonic() + 5
    while True:
        try:
            with file_guard(guard, exclusive=True):
                break
        except ValueError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def test_run_stage_reports_launch_failure_without_child_exit_evidence(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    from preparation_runner import run_stage

    with create_job(tmp_path / "prefix", selection, ("download",)) as job:
        with pytest.raises(ValueError, match="did not report an exit"):
            run_stage(
                job,
                "download",
                (str(tmp_path / "missing-executable"),),
                verify=lambda: None,
                confirm_stopped=lambda: None,
            )

        assert "missing-executable" in job.log_path("download").read_text()
        assert read_job(job.directory).stages[0].returncode is None


def test_run_stage_passes_validated_data_guard_to_host_worker(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    import sys

    from lifecycle_locks import data_guard
    from preparation_runner import run_stage

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    models = Path(selection.models)
    worker = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1])\n"
        "from lifecycle_locks import data_guard\n"
        "with data_guard(Path(sys.argv[2]), exclusive=True, inherited=int(sys.argv[3])):\n"
        "    print('Holding the inherited guard')\n"
    )

    with (
        data_guard(models, exclusive=True) as guard,
        create_job(tmp_path / "prefix", selection, ("download",)) as job,
    ):
        run_stage(
            job,
            "download",
            (sys.executable, "-c", worker, str(scripts), str(models), str(guard)),
            guards=(guard,),
            verify=lambda: None,
            confirm_stopped=lambda: None,
        )

        assert job.record.state == "completed"
        assert "Holding the inherited guard" in job.log_path("download").read_text()
        with (
            pytest.raises(ValueError, match="Operation is busy"),
            data_guard(models, exclusive=True),
        ):
            pytest.fail("Worker released the parent's data guard")
