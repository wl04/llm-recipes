"""Create a visible, immutable Docker container before a start can be issued."""

from __future__ import annotations

import re
from dataclasses import dataclass

import paths
from docker_endpoint import DockerEngine
from serving_engines import pending_serving_create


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
    prefix = paths.runtime_prefix().expanduser().resolve()
    with pending_serving_create(prefix, engine, daemon) as operation:
        label = "io.llm-recipes.serve-creation"
        identity = engine.observe(
            "container", "create", "--pull=never", "--label", f"{label}={operation}", *arguments
        )
        if not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise ValueError("Docker did not return a full container ID")
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed before starting the container")
        template = '{{.Id}} {{index .Config.Labels "' + label + '"}}'
        inspected = engine.observe("container", "inspect", "--format", template, identity)
        if inspected != f"{identity} {operation}" or engine.identity() != daemon:
            raise ValueError("Cannot verify the created container on its Docker daemon")
    return ServingContainer(identity, engine)
