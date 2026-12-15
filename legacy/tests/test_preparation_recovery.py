import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from launcher import Recipe
from preparation_jobs import PreparationSelection, capture_selection, create_job, read_job
from preparation_recovery import container_name, reconcile_job, request_cancel
from preparation_runner import StageCancelled, run_stage, run_waited_command


@pytest.fixture
def selection(tmp_path: Path) -> PreparationSelection:
    directory = tmp_path / "example"
    directory.mkdir()
    pin = directory / "pin"
    pin.write_text("pinned")
    recipe = Recipe(
        "example",
        directory,
        "strata",
        tmp_path / "runtime",
        "strata",
        "strata",
        "sha256:" + "a" * 64,
        8000,
        8192,
        "off",
        "off",
    )
    return capture_selection(
        recipe,
        tmp_path / "models",
        scripts=tmp_path / "scripts",
        inputs=(pin,),
    )


def test_cancel_stops_owned_worker_before_marking_stage_cancelled(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    with create_job(tmp_path / "prefix", selection, ("download",)) as job:

        def observe(output: str) -> None:
            if "waiting" in output:
                request_cancel(job.directory)

        def confirm_stopped() -> None:
            identity = read_job(job.directory).stages[0].process
            assert identity is not None
            with pytest.raises(ProcessLookupError):
                os.killpg(identity.pid, 0)

        with pytest.raises(StageCancelled):
            run_stage(
                job,
                "download",
                (sys.executable, "-c", "import time; print('waiting'); time.sleep(10)"),
                verify=lambda: pytest.fail("Cancelled stage verified"),
                confirm_stopped=confirm_stopped,
                progress=observe,
            )

        assert read_job(job.directory).state == "cancelled"


def test_reconcile_job_preserves_evidence_when_container_state_is_uncertain(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download", container=container_name(job.record.identifier, "download"))
        directory = job.directory

    def unavailable(_recipe: str, _container: str) -> None:
        raise ValueError("Docker unavailable")

    with pytest.raises(ValueError, match="Docker unavailable"):
        reconcile_job(prefix, directory.name, confirm_container=unavailable)

    assert read_job(directory).state == "needs-recovery"


def test_reconcile_job_retires_abandoned_intent_without_verifying_artifacts(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download")
        directory = job.directory

    record = reconcile_job(prefix, directory.name)

    assert record.state == "failed"
    assert record == read_job(directory)
    assert record.stages[0].returncode is None
    assert not record.stages[0].verified


def test_reconcile_job_uses_durable_waiter_result_when_frontend_lost_exit(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    import subprocess

    from preparation_jobs import identify_process, record_worker_result

    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download")
        directory = job.directory
        with subprocess.Popen(
            [sys.executable, "-c", "input()"],
            stdin=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            identity = identify_process(process.pid)
            assert identity is not None
            job.record_process("download", identity)
            process.communicate(b"finish\n")
        record_worker_result(directory, "download", "0")

    assert reconcile_job(prefix, directory.name).state == "failed"
    assert not read_job(directory).stages[0].verified


@pytest.mark.parametrize(
    ("outcome", "other_boot", "stopped"),
    [
        (b"0\n", False, True),
        (b"0\n", True, True),
        (b"not-started\n", False, True),
        (b"launch-failed\n", False, True),
        (b"1\n", False, False),
        (b"0" + b" " * 32 + b"1\n", False, False),
        (None, True, False),
    ],
)
def test_reconcile_job_preserves_schema_one_history_and_requires_exact_legacy_build_exit(
    tmp_path: Path,
    selection: PreparationSelection,
    outcome: bytes | None,
    other_boot: bool,
    stopped: bool,
) -> None:
    from preparation_jobs import ProcessIdentity

    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("build", "download")) as job:
        job.begin_stage("build")
        directory = job.directory
        job.log_path("build")

        def record_process(identity: ProcessIdentity) -> None:
            if other_boot:
                identity = replace(identity, boot_id="00000000-0000-0000-0000-000000000000")
            job.record_process("build", identity)

        run_waited_command(directory, "build", ("/bin/true",), record_process, (job.writer,), None)
    result = directory / "build.exit"
    if outcome is None:
        result.unlink()
    else:
        result.write_bytes(outcome)
    saved = json.loads((directory / "record.json").read_bytes())
    assert saved["schema"] == 1
    assert "pinned_build" not in saved
    assert json.loads(json.dumps(read_job(directory).as_dict())) == saved

    if stopped:
        assert reconcile_job(prefix, directory.name).state == "failed"
    else:
        with pytest.raises(
            ValueError, match=r"Docker build outcome|build waiter|Invalid preparation worker"
        ):
            reconcile_job(prefix, directory.name)

    record = read_job(directory)
    assert record.schema == 1
    assert record.state == ("failed" if stopped else "needs-recovery")
    assert not any(stage.verified for stage in record.stages)
    assert record.stages[1].state == "pending"


def test_reconcile_job_refuses_container_intent_belonging_to_another_job(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download", container=container_name("0" * 32, "download"))
        directory = job.directory

    with pytest.raises(ValueError, match="not bound"):
        reconcile_job(
            prefix, directory.name, confirm_container=lambda _, __: pytest.fail("Inspected")
        )

    assert read_job(directory).state == "needs-recovery"


def test_confirm_container_stopped_refuses_to_stop_foreign_labelled_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import preparation_recovery

    name = container_name("1" * 32, "download")
    identity = "a" * 64

    def docker(*args: str, timeout: int = 15) -> str:
        if args[:2] == ("container", "ls"):
            return f"{identity}\t{name}"
        if args == ("container", "inspect", identity):
            return json.dumps(
                [
                    {
                        "Id": identity,
                        "Name": f"/{name}",
                        "State": {"Status": "running"},
                        "Config": {
                            "Labels": {
                                "io.llm-recipes.recipe": "foreign",
                                "io.llm-recipes.operation": "1" * 32 + "-download",
                            }
                        },
                    }
                ]
            )
        pytest.fail(f"Unexpected mutation: {args}")

    monkeypatch.setattr(preparation_recovery, "_docker", docker)

    with pytest.raises(ValueError, match="labels do not match"):
        preparation_recovery.confirm_container_stopped("example", name, stop=True)


def test_confirm_container_stopped_detects_relabelled_name_from_operation_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import preparation_recovery

    operation = "1" * 32 + "-download"
    name = container_name("1" * 32, "download")
    identity = "a" * 64

    def docker(*args: str, timeout: int = 15) -> str:
        if args[:2] == ("container", "ls"):
            return f"{identity}\trenamed\t{operation}"
        if args == ("container", "inspect", identity):
            return json.dumps(
                [
                    {
                        "Id": identity,
                        "Name": "/renamed",
                        "State": {"Status": "running", "Running": True},
                        "Config": {
                            "Labels": {
                                "io.llm-recipes.recipe": "example",
                                "io.llm-recipes.operation": operation,
                            }
                        },
                    }
                ]
            )
        pytest.fail(f"Unexpected mutation: {args}")

    monkeypatch.setattr(preparation_recovery, "_docker", docker)

    with pytest.raises(ValueError, match="not confirmed stopped"):
        preparation_recovery.confirm_container_stopped("example", name)


@pytest.mark.parametrize("running", [False, True])
def test_retire_preparation_container_only_removes_stopped_owned_identity(
    monkeypatch: pytest.MonkeyPatch,
    running: bool,
) -> None:
    import json

    import preparation_recovery

    operation = "d" * 32 + "-direct"
    identity = "c" * 64
    retired: list[tuple[str, ...]] = []

    def docker(*args: str, timeout: int = 15) -> str:
        if args[:2] == ("container", "ls"):
            return f"{identity}\tllm-recipes-prepare-{operation}\t{operation}"
        if args == ("container", "inspect", identity):
            return json.dumps(
                [
                    {
                        "Id": identity,
                        "State": {"Running": running, "Status": "running" if running else "exited"},
                        "Config": {
                            "Labels": {
                                "io.llm-recipes.recipe": "example",
                                "io.llm-recipes.operation": operation,
                            }
                        },
                    }
                ]
            )
        retired.append(args)
        return identity

    monkeypatch.setattr(preparation_recovery, "_docker", docker)

    if running:
        with pytest.raises(ValueError, match="not confirmed stopped"):
            preparation_recovery.retire_preparation_container("example", operation=operation)
        assert retired == []
    else:
        preparation_recovery.retire_preparation_container("example", operation=operation)
        assert retired == [("container", "rm", identity)]


def test_reconcile_job_recovers_waiter_that_never_received_launch_permission(
    tmp_path: Path,
    selection: PreparationSelection,
) -> None:
    import subprocess

    import preparation_runner
    from preparation_jobs import identify_process

    prefix = tmp_path / "prefix"
    marker = tmp_path / "ran"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download")
        directory = job.directory
        with job.log_path("download").open("wb") as output:
            descriptor = output.fileno()
            with subprocess.Popen(
                [
                    sys.executable,
                    preparation_runner.__file__,
                    str(descriptor),
                    str(directory),
                    "download",
                    "touch",
                    str(marker),
                ],
                stdin=subprocess.PIPE,
                start_new_session=True,
                pass_fds=(descriptor,),
            ) as waiter:
                identity = identify_process(waiter.pid)
                assert identity is not None
                job.record_process("download", identity)
                waiter.communicate()

    assert reconcile_job(prefix, directory.name).state == "failed"
    assert not marker.exists()
