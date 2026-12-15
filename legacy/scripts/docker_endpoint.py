"""Run Docker commands against one explicitly selected local daemon endpoint."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


def _sudo_docker(*arguments: str, interactive: bool) -> list[str]:
    return ["sudo", *([] if interactive else ["-n"]), "docker", *arguments]


def _capture(command: list[str], *, interactive: bool) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=None if interactive else 15, check=True
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("Timed out inspecting the Docker daemon") from error
    return result.stdout.strip()


def _unix_socket_path(endpoint: str) -> Path:
    if not isinstance(endpoint, str):
        raise ValueError("Invalid Docker endpoint")
    socket = endpoint.removeprefix("unix://")
    path = Path(socket)
    if socket == endpoint or not path.is_absolute() or any(c in socket for c in "\n\r\0"):
        raise ValueError("Artifact operations require a local Docker Unix socket")
    return path


def validate_saved_endpoint(endpoint: str) -> None:
    """Check the canonical spelling of a saved endpoint without resolving its socket."""
    path = _unix_socket_path(endpoint)
    if endpoint != f"unix://{path}" or path.anchor != "/" or ".." in path.parts:
        raise ValueError("Invalid saved Docker Unix socket endpoint")


@dataclass(frozen=True)
class DockerEngine:
    endpoint: str
    interactive: bool

    @classmethod
    def current(cls, *, interactive: bool) -> DockerEngine:
        endpoint = _capture(
            _sudo_docker(
                "context",
                "inspect",
                "--format",
                "{{.Endpoints.docker.Host}}",
                interactive=interactive,
            ),
            interactive=interactive,
        )
        return cls.from_endpoint(endpoint, interactive=interactive)

    @classmethod
    def from_endpoint(cls, endpoint: str, *, interactive: bool) -> DockerEngine:
        return cls(f"unix://{_unix_socket_path(endpoint).resolve()}", interactive)

    def argv(self, *arguments: str) -> list[str]:
        return _sudo_docker("--host", self.endpoint, *arguments, interactive=self.interactive)

    def observe(self, *arguments: str) -> str:
        return _capture(self.argv(*arguments), interactive=self.interactive)

    def resolve_mount_source(self, path: Path) -> Path:
        """Confirm the path even when only the daemon can traverse its ancestors."""
        sudo = ["sudo"] if self.interactive else ["sudo", "-n"]
        command = [*sudo, "realpath", "--canonicalize-existing", "--zero", "--", str(path)]
        try:
            result = subprocess.run(
                command, capture_output=True, check=True, timeout=None if self.interactive else 15
            )
        except subprocess.CalledProcessError as error:
            detail = os.fsdecode(error.stderr).strip() if error.stderr else "no resolved path"
            raise ValueError(f"Cannot resolve Docker mount source {path}: {detail}") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"Cannot resolve Docker mount source {path}: {error}") from error
        resolved, separator, remainder = os.fsdecode(result.stdout).partition("\0")
        if not separator or remainder or not Path(resolved).is_absolute():
            raise ValueError(f"Invalid resolved Docker mount source: {path}")
        return Path(resolved)

    def identity(self) -> str:
        identity = self.observe("info", "--format", "{{.ID}}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:-]{0,127}", identity):
            raise ValueError("Invalid Docker daemon identity")
        return identity
