"""Create a visible, immutable Docker container before a start can be issued."""

from __future__ import annotations

import re
from dataclasses import dataclass

from docker_endpoint import DockerEngine


@dataclass(frozen=True)
class ServingContainer:
    identity: str
    engine: DockerEngine

    def start_command(self, *, attached: bool) -> list[str]:
        flags = ["--attach"] if attached else []
        return self.engine.argv("container", "start", *flags, self.identity)


def create_serving_container(command: list[str], engine: DockerEngine) -> ServingContainer:
    """The daemon can finish an abandoned create but cannot start the container itself."""
    if command[:3] != ["sudo", "docker", "run"]:
        raise ValueError("Unexpected serving command")
    arguments = [arg for arg in command[3:] if arg not in {"--detach", "--pull=never"}]
    daemon = engine.identity()
    identity = engine.observe("container", "create", "--pull=never", *arguments)
    if not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("Docker did not return a full container ID")
    if engine.identity() != daemon:
        raise ValueError("Docker daemon changed before starting the container")
    return ServingContainer(identity, engine)
