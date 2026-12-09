from unittest.mock import Mock

import pytest
from docker_endpoint import DockerEngine
from serving_start import create_serving_container

IDENTITY = "d" * 64


def test_create_serving_container_pins_local_image_before_handoff() -> None:
    engine = Mock(spec=DockerEngine)
    engine.identity.return_value = "daemon-a"
    engine.observe.return_value = IDENTITY
    command = ["sudo", "docker", "run", "--rm", "--detach", "llm-recipes/example:stable"]

    container = create_serving_container(command, engine)

    assert container.identity == IDENTITY
    engine.observe.assert_called_once_with(
        "container", "create", "--pull=never", "--rm", "llm-recipes/example:stable"
    )
    container.start_command(attached=False)
    engine.argv.assert_called_once_with("container", "start", IDENTITY)


def test_create_serving_container_refuses_to_handoff_when_daemon_changes() -> None:
    engine = Mock(spec=DockerEngine)
    engine.identity.side_effect = ["daemon-a", "daemon-b"]
    engine.observe.return_value = IDENTITY

    with pytest.raises(ValueError, match="Docker daemon changed"):
        create_serving_container(["sudo", "docker", "run", "--rm", "image"], engine)

    engine.argv.assert_not_called()
