"""Create a visible, immutable Docker container before a start can be issued."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import paths
from docker_endpoint import DockerEngine
from serving_engines import CREATION_LABEL, pending_serving_create, verify_created_container


@dataclass(frozen=True)
class ServingContainer:
    identity: str
    engine: DockerEngine
    daemon: str | None = None

    def start_command(self, *, attached: bool) -> list[str]:
        flags = ["--attach"] if attached else []
        return self.engine.argv("container", "start", *flags, self.identity)


def create_serving_container(
    command: list[str],
    engine: DockerEngine,
    *,
    expected_daemon: str | None = None,
    prefix: Path | None = None,
) -> ServingContainer:
    """The daemon can finish an abandoned create but cannot start the container itself."""
    if command[:3] != ["sudo", "docker", "run"]:
        raise ValueError("Unexpected serving command")
    daemon = engine.identity()
    if expected_daemon is not None and daemon != expected_daemon:
        raise ValueError("Docker daemon changed after image inspection")
    prefix = (prefix or paths.runtime_prefix()).expanduser().resolve()
    with pending_serving_create(prefix, engine, daemon) as operation:
        return create_labeled_container(command, engine, daemon, operation)


def create_labeled_container(
    command: list[str], engine: DockerEngine, daemon: str, operation: str
) -> ServingContainer:
    """Create under the caller's durable operation marker and confirm the immutable ID."""
    if command[:3] != ["sudo", "docker", "run"]:
        raise ValueError("Unexpected serving command")
    arguments = [arg for arg in command[3:] if arg not in {"--detach", "--pull=never"}]
    if engine.identity() != daemon:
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
    return ServingContainer(identity, engine, daemon)
