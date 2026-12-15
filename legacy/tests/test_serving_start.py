import os
from pathlib import Path
from unittest.mock import Mock, call

import paths
import pytest
import serving_engines
from docker_endpoint import DockerEngine
from serving_engines import engine_observations
from serving_start import create_serving_container

IDENTITY = "d" * 64


def test_create_serving_container_pins_local_image_before_handoff() -> None:
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.return_value = "daemon-a"
    operations: list[str] = []

    def observe(*args: str) -> str:
        if args[1] == "create":
            operation = args[4].split("=", 1)[1]
            operations.append(operation)
            return IDENTITY
        return f"{IDENTITY} {operations[0]}"

    engine.observe.side_effect = observe
    command = ["sudo", "docker", "run", "--rm", "--detach", "llm-recipes/example:stable"]

    container = create_serving_container(command, engine)

    assert container.identity == IDENTITY
    assert engine.observe.call_args_list[0] == call(
        "container",
        "create",
        "--pull=never",
        "--label",
        f"io.llm-recipes.serve-creation={operations[0]}",
        "--rm",
        "llm-recipes/example:stable",
    )
    container.start_command(attached=False)
    engine.argv.assert_called_once_with("container", "start", IDENTITY)


def test_create_serving_container_refuses_to_handoff_when_daemon_changes() -> None:
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.side_effect = ["daemon-a", "daemon-b"]
    engine.observe.return_value = IDENTITY

    with pytest.raises(ValueError, match="Docker daemon changed"):
        create_serving_container(["sudo", "docker", "run", "--rm", "image"], engine)

    engine.argv.assert_not_called()
    stable = Mock(spec=DockerEngine, endpoint=engine.endpoint)
    stable.identity.return_value = "daemon-a"
    with pytest.raises(ValueError, match="Unresolved serving container creation"):
        engine_observations(paths.runtime_prefix(), stable)


def test_create_serving_container_does_not_call_create_when_evidence_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.return_value = "daemon-a"

    def fail(_directory: int, _name: str, _content: bytes) -> None:
        raise OSError("registry write failed")

    monkeypatch.setattr(serving_engines, "_publish_record", fail)

    with pytest.raises(OSError, match="registry write failed"):
        create_serving_container(["sudo", "docker", "run", "image"], engine)

    engine.observe.assert_not_called()


def test_create_serving_container_stays_idle_when_prefix_parent_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "new-parent" / "runtime"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(nested))
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.return_value = "daemon-a"
    sync = os.fsync

    def sync_directory(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), tmp_path.stat()):
            raise OSError("prefix ancestor sync failed")
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", sync_directory)

    with pytest.raises(OSError, match="prefix ancestor sync failed"):
        create_serving_container(["sudo", "docker", "run", "image"], engine)

    engine.observe.assert_not_called()
