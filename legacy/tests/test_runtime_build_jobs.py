import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import install
import pytest
import runtime_build_jobs as jobs
import upgrade_runtime
import upgrade_strata
from lifecycle_locks import OperationBusy
from preparation_jobs import (
    ProcessIdentity,
    cancellation_requested,
    identify_process,
    record_worker_result,
)
from runtime_build_plan import RuntimeBuildPlan, plan_exact_build, plan_latest_build
from test_runtime_build_plan import runtime_checkout as runtime_checkout

IMAGE_ID = "sha256:" + "a" * 64


class DockerBuild:
    def __init__(
        self, *, interrupt: bool = False, exit_code: int = 0, image_id: str = IMAGE_ID
    ) -> None:
        self.interrupt = interrupt
        self.exit_code = exit_code
        self.image_id = image_id
        self.commands: list[tuple[str, ...]] = []
        self.labels: dict[str, str] = {}

    def run(
        self,
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int]:
        if progress is not None:
            progress("build progress\n")
        self.commands.append(command)
        assert guards
        assert command[:3] == ("sudo", "docker", "build")
        assert "--tag" not in command
        assert command[command.index("--platform") + 1] == "linux/amd64"
        assert Path(command[-1], "Dockerfile").is_file()
        self.labels = dict(
            entry.split("=", 1) for flag, entry in pairwise(command) if flag == "--label"
        )
        identity = identify_process(os.getpid())
        assert identity is not None
        record_process(identity)
        if self.exit_code == 0:
            Path(command[command.index("--iidfile") + 1]).write_text(self.image_id)
        record_worker_result(directory, name, str(self.exit_code))
        if self.interrupt:
            raise RuntimeError("lost frontend")
        return 1, self.exit_code

    def capture(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        assert command == ["sudo", "-n", "docker", "image", "inspect", self.image_id]
        stdout = json.dumps([{"Id": self.image_id, "Config": {"Labels": self.labels}}])
        return subprocess.CompletedProcess(command, 0, stdout, "")


def approval(source: Path) -> tuple[jobs.BuildScope, RuntimeBuildPlan, jobs.BuildJob]:
    prefix = source.parent / "prefix"
    plan = plan_exact_build(source, prefix, "strata", "default", max_jobs=2)
    scope = jobs.BuildScope(source, prefix)
    return scope, plan, jobs.approve_runtime_build(plan)


def test_build_time_survives_execution_and_is_unknown_for_legacy_records(
    runtime_checkout: Path,
) -> None:
    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    result = jobs.run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)

    assert build.created_at is not None
    assert jobs.runtime_build_status(scope, build.identifier).created_at == build.created_at
    record = scope.job_directory(result.identifier) / "record.json"
    old = json.loads(record.read_bytes())
    del old["created_at"]
    record.write_text(json.dumps(old))
    assert jobs.runtime_build_status(scope, build.identifier).created_at is None


def test_run_runtime_build_records_owned_context_for_its_attempt(runtime_checkout: Path) -> None:
    from build_scratch import read_context_receipt

    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    result = jobs.run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)

    entries = read_context_receipt(result.attempt_directory(scope))

    assert entries[0].relative == "."
    assert any(entry.relative == "Dockerfile" and entry.digest for entry in entries)


def test_run_runtime_build_keeps_building_when_context_ownership_is_too_large(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import build_scratch

    scope, _, build = approval(runtime_checkout)
    monkeypatch.setattr(build_scratch, "MAX_CONTEXT_ENTRIES", 1)
    docker = DockerBuild()

    result = jobs.run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)

    assert result.state == "succeeded"
    assert not (result.attempt_directory(scope) / build_scratch.CONTEXT_RECEIPT).exists()


def test_execute_publishes_immutable_provenance_from_saved_plan(runtime_checkout: Path) -> None:
    scope, plan, pending = approval(runtime_checkout)
    fake = DockerBuild()

    completed = jobs.run_runtime_build(
        scope, pending.identifier, run=fake.run, capture=fake.capture
    )

    assert completed.state == "succeeded"
    assert completed.image_id == IMAGE_ID
    assert completed.plan_sha256 == plan.fingerprint
    assert jobs.runtime_build_status(scope, pending.identifier) == completed
    assert jobs.inspect_runtime_build_result(scope, pending.identifier, capture=fake.capture) == (
        plan,
        completed,
    )
    assert "MAX_JOBS=2" in fake.commands[0]
    assert re.fullmatch("[0-9a-f]{32}", completed.identifier)


def test_reconcile_uses_worker_exit_and_image_identity_without_running_again(
    runtime_checkout: Path,
) -> None:
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild(interrupt=True)
    with pytest.raises(RuntimeError, match="lost frontend"):
        jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)

    completed = jobs.reconcile_runtime_build(scope, pending.identifier, capture=fake.capture)

    assert completed.state == "succeeded"
    assert completed.image_id == IMAGE_ID
    assert len(fake.commands) == 1


def test_execute_omits_apt_refresh_for_non_apt_runtime(runtime_checkout: Path) -> None:
    scope = jobs.BuildScope(runtime_checkout, runtime_checkout.parent / "prefix")
    plan = plan_exact_build(scope.checkout, scope.prefix, "comfyui", "default")
    pending = jobs.approve_runtime_build(plan)
    fake = DockerBuild()

    jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)

    assert not any(arg.startswith("APT_REFRESH=") for arg in fake.commands[0])


def test_retry_builds_saved_latest_bytes_without_resolving_again(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(runtime_checkout, runtime_checkout.parent / "prefix")
    resolver = Mock(wraps=upgrade_runtime.resolve_latest_runtime)
    monkeypatch.setattr(upgrade_runtime, "resolve_latest_runtime", resolver)
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v1.9.0",))
    monkeypatch.setattr(
        upgrade_runtime,
        "registry_tags",
        lambda *_: [
            {
                "name": "10.2.0-full",
                "images": [{"os": "linux", "architecture": "amd64", "digest": IMAGE_ID}],
            }
        ],
    )
    monkeypatch.setattr(upgrade_strata, "release", lambda *_: ("b" * 40, "c" * 64, "1.9.0"))
    plan = plan_latest_build(scope.checkout, scope.prefix, "strata", "default")
    pending = jobs.approve_runtime_build(plan)
    fake = DockerBuild(exit_code=3)
    failed = jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    resolver.side_effect = AssertionError("Upstream changed and must not be queried")
    fake.exit_code = 0

    completed = jobs.run_runtime_build(scope, failed.identifier, run=fake.run, capture=fake.capture)

    assert (failed.state, failed.returncode) == ("failed", 3)
    assert completed.state == "succeeded"
    assert completed.plan_sha256 == failed.plan_sha256 == plan.fingerprint
    assert completed.attempt != failed.attempt
    assert resolver.call_count == 1
    refresh_args = [
        arg for command in fake.commands for arg in command if arg.startswith("APT_REFRESH=")
    ]
    assert len(set(refresh_args)) == len(refresh_args) == 2


def test_active_build_holds_writer_lease_until_cancelled(runtime_checkout: Path) -> None:
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild()

    def cancel_running(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int]:
        observed = jobs.runtime_build_status(scope, pending.identifier)
        assert observed.state == "running"
        with pytest.raises(OperationBusy):
            jobs.reconcile_runtime_build(scope, pending.identifier, capture=fake.capture)
        with pytest.raises(OperationBusy):
            jobs.run_runtime_build(scope, pending.identifier, run=fake.run)
        jobs.cancel_runtime_build(scope, pending.identifier)
        return fake.run(directory, name, command, record_process, guards, progress)

    def unexpected_inspection(_command: list[str]) -> subprocess.CompletedProcess[str]:
        pytest.fail("A cancelled build must not publish an image")

    completed = jobs.run_runtime_build(
        scope, pending.identifier, run=cancel_running, capture=unexpected_inspection
    )

    assert completed.state == "cancelled"
    assert completed.image_id is None
    assert not (scope.prefix / "selections").exists()


def test_reconcile_refuses_missing_worker_exit_even_after_cancel(runtime_checkout: Path) -> None:
    scope, _, pending = approval(runtime_checkout)

    def lost_waiter(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int]:
        assert name == "build"
        assert directory.is_dir()
        assert command
        assert guards
        assert progress is None
        record_process(ProcessIdentity(123, 456, "2bc6e8e1-185e-4559-8125-df5cd3fa5555"))
        raise RuntimeError("lost waiter")

    with pytest.raises(RuntimeError, match="lost waiter"):
        jobs.run_runtime_build(scope, pending.identifier, run=lost_waiter)
    jobs.cancel_runtime_build(scope, pending.identifier)

    with pytest.raises(ValueError, match="Missing durable Docker client exit"):
        jobs.reconcile_runtime_build(scope, pending.identifier)
    with pytest.raises(ValueError, match="Cannot retry a running"):
        jobs.run_runtime_build(scope, pending.identifier)


def test_reconcile_refuses_docker_image_from_another_attempt(runtime_checkout: Path) -> None:
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild(interrupt=True)
    with pytest.raises(RuntimeError, match="lost frontend"):
        jobs.run_runtime_build(scope, pending.identifier, run=fake.run)
    fake.labels.clear()

    with pytest.raises(ValueError, match="does not belong to the approved attempt"):
        jobs.reconcile_runtime_build(scope, pending.identifier, capture=fake.capture)

    assert jobs.runtime_build_status(scope, pending.identifier).image_id is None


def test_status_rejects_job_relocated_to_another_prefix(runtime_checkout: Path) -> None:
    scope, _, pending = approval(runtime_checkout)
    other = jobs.BuildScope(scope.checkout, scope.prefix.with_name("other-prefix"))
    shutil.copytree(
        scope.job_directory(pending.identifier), other.job_directory(pending.identifier)
    )

    with pytest.raises(ValueError, match="approved scope"):
        jobs.runtime_build_status(other, pending.identifier)


def test_reconcile_records_proven_failure_after_installation_stamp_changes(
    runtime_checkout: Path,
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    install.build_snapshot(runtime_checkout, prefix / "app")
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild(exit_code=3, interrupt=True)
    with pytest.raises(RuntimeError, match="lost frontend"):
        jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    stamp = prefix / "app/VERSION"
    stamp.write_bytes(stamp.read_bytes() + b"\n")

    failed = jobs.reconcile_runtime_build(scope, pending.identifier, capture=fake.capture)

    assert (failed.state, failed.returncode) == ("failed", 3)
    with pytest.raises(ValueError, match="installation changed"):
        jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    assert len(fake.commands) == 1


def test_run_records_cancellation_when_checkout_inputs_change_while_running(
    runtime_checkout: Path,
) -> None:
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild(exit_code=130)

    def finish_cancelled(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int]:
        jobs.cancel_runtime_build(scope, pending.identifier)
        (scope.checkout / "runtimes/strata/container/Dockerfile").write_text("modified\n")
        return fake.run(directory, name, command, record_process, guards, progress)

    cancelled = jobs.run_runtime_build(
        scope, pending.identifier, run=finish_cancelled, capture=fake.capture
    )

    assert (cancelled.state, cancelled.returncode) == ("cancelled", 130)


def test_cancel_runtime_build_rejects_displayed_attempt_when_job_retries(
    runtime_checkout: Path,
) -> None:
    scope, _, pending = approval(runtime_checkout)
    failed = jobs.run_runtime_build(scope, pending.identifier, run=DockerBuild(exit_code=1).run)
    assert failed.attempt is not None

    def retry(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: Callable[[ProcessIdentity], None],
        guards: tuple[int, ...],
        progress: Callable[[str], None] | None,
    ) -> tuple[int, int]:
        current = jobs.runtime_build_status(scope, pending.identifier)
        assert current.attempt != failed.attempt

        with pytest.raises(ValueError, match="attempt changed"):
            jobs.cancel_runtime_build(scope, pending.identifier, expected_attempt=failed.attempt)

        assert not cancellation_requested(directory)
        return DockerBuild(exit_code=1).run(
            directory, name, command, record_process, guards, progress
        )

    jobs.run_runtime_build(scope, pending.identifier, run=retry)


def test_retry_refuses_stale_job_when_a_newer_attempt_has_finished(runtime_checkout: Path) -> None:
    scope, _, pending = approval(runtime_checkout)
    runner = DockerBuild(exit_code=1)
    displayed = jobs.run_runtime_build(scope, pending.identifier, run=runner.run)
    current = jobs.run_runtime_build(scope, pending.identifier, run=runner.run)
    assert current.attempt != displayed.attempt

    with pytest.raises(ValueError, match="attempt changed"):
        jobs.run_runtime_build(scope, pending.identifier, run=runner.run, expected_job=displayed)

    assert len(runner.commands) == 2
    assert jobs.runtime_build_status(scope, pending.identifier) == current


def test_reconcile_refuses_a_newer_interrupted_attempt_from_a_stale_view(
    runtime_checkout: Path,
) -> None:
    scope, _, pending = approval(runtime_checkout)
    failed = DockerBuild(exit_code=2)
    displayed = jobs.run_runtime_build(scope, pending.identifier, run=failed.run)
    interrupted = DockerBuild(exit_code=3, interrupt=True)
    with pytest.raises(RuntimeError, match="lost frontend"):
        jobs.run_runtime_build(scope, pending.identifier, run=interrupted.run)
    current = jobs.runtime_build_status(scope, pending.identifier)
    assert displayed.attempt
    assert current.attempt != displayed.attempt

    with pytest.raises(ValueError, match="attempt changed"):
        jobs.reconcile_runtime_build(scope, pending.identifier, expected_attempt=displayed.attempt)

    assert jobs.runtime_build_status(scope, pending.identifier) == current
