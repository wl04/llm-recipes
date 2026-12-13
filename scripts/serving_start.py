"""Create a visible, immutable Docker container before a start can be issued."""

from __future__ import annotations

from dataclasses import dataclass

import paths
from docker_endpoint import DockerEngine
from serving_engines import CREATION_LABEL, pending_serving_create, verify_created_container


@dataclass(frozen=True)
class ServingContainer:
    identity: str
    engine: DockerEngine

    def start_command(self, *, attached: bool) -> list[str]:
        flags = ["--attach"] if attached else []
        return self.engine.argv("container", "start", *flags, self.identity)


def create_serving_container(
    command: list[str], engine: DockerEngine, *, expected_daemon: str | None = None
) -> ServingContainer:
    """The daemon can finish an abandoned create but cannot start the container itself."""
    if command[:3] != ["sudo", "docker", "run"]:
        raise ValueError("Unexpected serving command")
    arguments = [arg for arg in command[3:] if arg not in {"--detach", "--pull=never"}]
    daemon = engine.identity()
    if expected_daemon is not None and daemon != expected_daemon:
        raise ValueError("Docker daemon changed after image inspection")
    prefix = paths.runtime_prefix().expanduser().resolve()
    with pending_serving_create(prefix, engine, daemon) as operation:
        if expected_daemon is not None and engine.identity() != expected_daemon:
            raise ValueError("Docker daemon changed before container creation")
        identity = engine.observe(
            "container",
            "create",
            "--pull=never",
            "--label",
            f"{CREATION_LABEL}={operation}",
            *arguments,
        )
        verify_created_container(engine, daemon, operation, identity)
    return ServingContainer(identity, engine)
