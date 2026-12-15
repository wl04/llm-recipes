"""Starting and stopping a launcher container for a baseline, with Docker faked."""

import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
from baseline import host, lifecycle
from docker_endpoint import DockerEngine
from doctor import Finding
from launcher import LaunchOptions, discover_recipes

ROOT = Path(__file__).resolve().parents[1]
RECIPE = discover_recipes(ROOT / "recipes")["strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"]
CONTAINER_ID = "abc123" + "0" * 58


def done(output: str = "", code: int = 0, error: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, output, error)


class FakeDocker:
    """Answers the docker commands the control issues and records them."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.managed = ""  # output of the managed-instance listing
        self.create_result = done(CONTAINER_ID)
        self.start_result = done()
        self.running = True
        self.present = True
        self.creation_operation = ""
        self.daemon = "fixture-daemon"
        self.stop_result = done()
        self.inspect_error: str | None = None

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if "ps" in command:
            if f"id={CONTAINER_ID}" in command:
                if self.inspect_error:
                    return done("", 1, self.inspect_error)
                visible = self.running or ("--all" in command and self.present)
                return done(CONTAINER_ID + "\n" if visible else "")
            return done(self.managed)
        if "info" in command:
            return done(self.daemon)
        if "create" in command:
            label = next(arg for arg in command if arg.startswith("io.llm-recipes.serve-creation="))
            self.creation_operation = label.split("=", 1)[1]
            return self.create_result
        if "inspect" in command:
            return done(f"{CONTAINER_ID} {self.creation_operation}")
        if "start" in command:
            return self.start_result
        if "stop" in command:
            if self.stop_result.returncode == 0:
                self.running = False
                self.present = False
            return self.stop_result
        if "rm" in command:
            self.present = False
            return done()
        raise AssertionError(command)


def make_control(
    tmp_path: Path,
    docker: FakeDocker,
    *,
    findings: list[Finding] | None = None,
    vram_gib: float | None = 0.2,
    record_facts: Callable[[host.ContainerInfo, DockerEngine], dict[str, object]] = (
        lambda _info, _engine: {}
    ),
) -> lifecycle.ContainerControl:
    options = LaunchOptions(
        "baseline", tmp_path / "models", tmp_path / "logs", 131072, "on", "cpu", 8080, True
    )
    (tmp_path / "models").mkdir(exist_ok=True)

    def resolve(instance: str) -> host.ContainerInfo:
        return host.ContainerInfo("abc123", 77, tmp_path / "cg", "sha256:img", "repo/image:tag")

    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.argv.side_effect = DockerEngine(engine.endpoint, interactive=False).argv

    def observe(*args: str) -> str:
        result = docker(engine.argv(*args))
        result.check_returncode()
        return result.stdout.strip()

    engine.observe.side_effect = observe
    engine.identity.side_effect = lambda: observe("info")

    return lifecycle.ContainerControl(
        RECIPE,
        options,
        run=docker,
        slow_run=docker,
        diagnose=lambda recipe, models: findings or [Finding("Docker", "PASS", "ok")],
        gpu_vram_gib=lambda: vram_gib,
        resolve=resolve,
        gpu_groups=lambda: [44, 105],
        record_facts=record_facts,
        docker_engine=lambda: engine,
    )


def test_preflight_passes_on_a_clean_machine(tmp_path: Path) -> None:
    make_control(tmp_path, FakeDocker()).preflight()


def test_preflight_reports_failed_diagnostics(tmp_path: Path) -> None:
    findings = [Finding("Model files", "FAIL", "shard missing"), Finding("Docker", "PASS", "ok")]

    with pytest.raises(lifecycle.LifecycleError, match="Model files: shard missing"):
        make_control(tmp_path, FakeDocker(), findings=findings).preflight()


@pytest.mark.parametrize("installed", [True, False])
def test_preflight_refuses_while_another_launcher_instance_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name if installed else None)
    docker = FakeDocker()
    docker.managed = "coding\nchat\n"

    with pytest.raises(lifecycle.LifecycleError, match="already running") as failure:
        make_control(tmp_path, docker).preflight()
    commands = str(failure.value).split("\n\n")[-1].splitlines()
    cli = ["llm-recipes"] if installed else ["python3", str(ROOT / "scripts/launch.py")]
    assert [shlex.split(line) for line in commands] == [
        [*cli, "stop", n] for n in ("coding", "chat")
    ]


def test_preflight_refuses_when_the_gpu_is_already_in_use(tmp_path: Path) -> None:
    with pytest.raises(lifecycle.LifecycleError, match=r"15\.3 GiB"):
        make_control(tmp_path, FakeDocker(), vram_gib=15.3).preflight()


def test_preflight_tolerates_unreadable_gpu_memory(tmp_path: Path) -> None:
    make_control(tmp_path, FakeDocker(), vram_gib=None).preflight()


def test_start_runs_a_detached_labeled_container_and_resolves_its_cgroup(tmp_path: Path) -> None:
    docker = FakeDocker()

    started = make_control(tmp_path, docker).start()

    command = next(c for c in docker.commands if "create" in c)
    assert command[:5] == ["sudo", "-n", "docker", "--host", "unix:///fixture.sock"]
    assert "--detach" not in command
    start = next(c for c in docker.commands if "start" in c)
    assert start[-3:] == ["container", "start", CONTAINER_ID]
    assert "io.llm-recipes.instance=baseline" in command
    assert f"{tmp_path / 'logs'}:/logs" in " ".join(command) or str(tmp_path / "logs") in " ".join(
        command
    )
    assert started.cgroup == tmp_path / "cg"
    assert started.meta["container_id"] == "abc123"
    assert started.meta["image_id"] == "sha256:img"
    assert started.meta["instance"] == "baseline"
    assert started.meta["launch_facts"] is None


def test_start_attaches_recorded_facts_to_the_started_meta(tmp_path: Path) -> None:
    facts = {"started_at": "2026-11-15T12:00:00+00:00", "host": {"hostname": "bench"}}

    started = make_control(
        tmp_path, FakeDocker(), record_facts=lambda _info, _engine: dict(facts)
    ).start()

    assert started.meta["launch_facts"] == facts


def test_start_reports_failure_when_facts_cannot_be_recorded(tmp_path: Path) -> None:
    def broken_facts(_info: host.ContainerInfo, _engine: DockerEngine) -> dict[str, object]:
        raise OSError("log directory is not writable")

    docker = FakeDocker()

    with pytest.raises(lifecycle.LifecycleError, match="start facts"):
        make_control(tmp_path, docker, record_facts=broken_facts).start()

    assert any("start" in command for command in docker.commands)


def test_start_reports_a_failed_launch_with_docker_output(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.start_result = done("", 125, "port is already allocated")

    with pytest.raises(lifecycle.LifecycleError, match="port is already allocated"):
        make_control(tmp_path, docker).start()


def test_start_rejects_invalid_options_before_running_docker(tmp_path: Path) -> None:
    docker = FakeDocker()
    control = make_control(tmp_path, docker)
    control._options = LaunchOptions(
        "baseline", tmp_path / "models", tmp_path / "logs", 100, "on", "cpu", 8080, True
    )

    with pytest.raises(lifecycle.LifecycleError, match="context"):
        control.start()

    assert not any("start" in command for command in docker.commands)


def test_is_running_asks_docker_about_the_container(tmp_path: Path) -> None:
    docker = FakeDocker()
    control = make_control(tmp_path, docker)

    control.start()
    assert control.is_running() is True
    docker.running = False
    assert control.is_running() is False


def test_stop_targets_the_owned_container_id(tmp_path: Path) -> None:
    docker = FakeDocker()

    control = make_control(tmp_path, docker)
    control.start()
    control.stop()

    engine = DockerEngine("unix:///fixture.sock", interactive=False)
    assert engine.argv("container", "stop", CONTAINER_ID) in docker.commands


def test_stop_does_nothing_when_the_container_is_already_gone(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.running = False
    docker.present = False

    control = make_control(tmp_path, docker)
    control.start()
    control.stop()

    assert not any("stop" in command for command in docker.commands)


def test_stop_failure_says_which_command_to_run(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.stop_result = done("", 1, "daemon error")

    control = make_control(tmp_path, docker)
    control.start()
    with pytest.raises(lifecycle.LifecycleError) as error:
        control.stop()
    assert f"docker --host unix:///fixture.sock container stop {CONTAINER_ID}" in str(error.value)


def test_stop_reports_expired_sudo_for_owned_container(tmp_path: Path) -> None:
    docker = FakeDocker()
    control = make_control(tmp_path, docker)
    control.start()
    docker.inspect_error = "sudo: a password is required"

    with pytest.raises(lifecycle.LifecycleError, match="a password is required"):
        control.stop()


def test_stop_removes_an_owned_created_container_when_it_never_started(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.running = False
    control = make_control(tmp_path, docker)
    control.start()

    control.stop()

    assert any(command[-3:] == ["container", "rm", CONTAINER_ID] for command in docker.commands)


def test_stop_does_not_touch_an_unowned_container_after_start_failure(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.create_result = done("", 125, "name is already in use")
    control = make_control(tmp_path, docker)
    with pytest.raises(lifecycle.LifecycleError, match="already in use"):
        control.start()

    control.stop()

    assert docker.running
    assert not any("stop" in command for command in docker.commands)


def test_stop_refuses_to_confirm_cleanup_when_docker_daemon_changes(tmp_path: Path) -> None:
    docker = FakeDocker()
    control = make_control(tmp_path, docker)
    control.start()
    docker.daemon = "replacement-daemon"

    with pytest.raises(lifecycle.LifecycleError, match="daemon changed"):
        control.stop()

    assert docker.running
    assert not any("stop" in command for command in docker.commands)
