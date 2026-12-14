"""Bind approved Docker mutations to the connection that reported the daemon ID."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode

from docker_endpoint import DockerEngine
from private_records import read_bounded_record, replace_private_record

_SOCKET_TIMEOUT = 15
_MAX_RESPONSE = 2**20
TAG_OCCUPIED = 73
_SKIPPED_RECEIPT = "publish-skipped.json"


class BoundDocker(http.client.HTTPConnection):
    def connect(self) -> None:
        # HTTPConnection normally reconnects after EOF or a Connection: close response.
        raise ValueError("The approved Docker connection closed; refusing to reconnect")

    def request_result(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, object] | None = None,
        timeout: int = _SOCKET_TIMEOUT,
    ) -> tuple[int, str]:
        if self.sock is None:
            raise ValueError("The approved Docker connection closed; refusing to reconnect")
        self.sock.settimeout(timeout)
        try:
            if payload is None:
                self.request(method, path)
            else:
                self.request(
                    method, path, json.dumps(payload), {"Content-Type": "application/json"}
                )
            with self.getresponse() as response:
                body = response.read(_MAX_RESPONSE + 1)
                if len(body) > _MAX_RESPONSE:
                    raise ValueError("Docker response exceeds the inspection limit")
                return response.status, body.decode()
        except (OSError, http.client.HTTPException) as error:
            raise ValueError(f"Approved Docker connection failed: {error}") from error

    def require(
        self,
        method: str,
        path: str,
        status: int,
        *,
        payload: dict[str, object] | None = None,
        timeout: int = _SOCKET_TIMEOUT,
    ) -> str:
        actual, body = self.request_result(method, path, payload=payload, timeout=timeout)
        if actual != status:
            raise ValueError(f"Docker {method} {path} returned HTTP {actual}")
        return body


def docker_object(body: str) -> dict[str, object]:
    try:
        value = json.loads(body)
    except json.JSONDecodeError as error:
        raise ValueError("Invalid Docker object response") from error
    if not isinstance(value, dict):
        raise ValueError("Invalid Docker object response")
    return value


@contextmanager
def approved_docker(engine: DockerEngine, daemon: str) -> Iterator[BoundDocker]:
    """Connect without elevation and never resolve the socket again on this connection."""
    path = engine.endpoint.removeprefix("unix://")
    if path == engine.endpoint or not Path(path).is_absolute():
        raise ValueError("Approved Docker work requires a local Unix socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(_SOCKET_TIMEOUT)
        try:
            peer.connect(path)
        except OSError as error:
            raise ValueError(
                "Approved Docker work requires direct access to a supported local Docker socket "
                "without sudo: "
                f"{error}"
            ) from error
        with closing(BoundDocker("localhost")) as connection:
            connection.sock = peer
            info = docker_object(connection.require("GET", "/info", 200))
            if info.get("ID") != daemon:
                raise ValueError("Docker daemon changed; reload the runtime review")
            if connection.sock is None:
                raise ValueError("The Docker daemon does not keep the approved connection open")
            yield connection


def image_path(reference: str) -> str:
    return f"/images/{quote(reference, safe='')}"


def _image_missing(reference: str, status: int, body: str) -> bool:
    return status == 404 and docker_object(body).get("message") == f"No such image: {reference}"


def capture_bound_image(
    engine: DockerEngine, daemon: str, command: list[str]
) -> subprocess.CompletedProcess[str]:
    """Inspect an image on the approved daemon."""
    reference = command[-1]
    with approved_docker(engine, daemon) as docker:
        if command[2:4] == ["image", "inspect"]:
            status, body = docker.request_result("GET", f"{image_path(reference)}/json")
            if _image_missing(reference, status, body):
                return subprocess.CompletedProcess(command, 1, "", f"No such image: {reference}")
            if status == 200:
                return subprocess.CompletedProcess(command, 0, body, "")
        else:
            raise ValueError("Unexpected approved Docker image command")
    raise ValueError(f"Approved Docker image request returned HTTP {status}")


class TagOccupied(ValueError):
    """The worker saw an existing tag before attempting the POST."""


@dataclass(frozen=True)
class SkippedPublication:
    endpoint: str
    daemon: str
    source: str
    target: str

    def _content(self, directory: Path) -> bytes:
        return json.dumps(
            {
                "schema": 1,
                "job": directory.name,
                "endpoint": self.endpoint,
                "daemon": self.daemon,
                "source": self.source,
                "target": self.target,
                "outcome": "tag-occupied-before-post",
            }
        ).encode()

    def record(self, directory: Path) -> None:
        if directory.resolve() != directory:
            raise ValueError("Redirected publication directory")
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            replace_private_record(descriptor, _SKIPPED_RECEIPT, self._content(directory))
        finally:
            os.close(descriptor)

    def verify(self, directory: Path) -> None:
        expected = self._content(directory)
        try:
            saved = read_bounded_record(directory / _SKIPPED_RECEIPT, max_bytes=len(expected))
        except (OSError, ValueError) as error:
            raise ValueError("Cannot verify skipped publication receipt") from error
        if saved != expected:
            raise ValueError("Skipped publication does not match the recorded attempt")


def publish_image(engine: DockerEngine, daemon: str, image_id: str, target: str) -> None:
    """Confirm absence and tag the immutable source on the same daemon connection."""
    repository, separator, tag = target.rpartition(":")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) or not (repository and separator and tag):
        raise ValueError("Invalid approved runtime tag or immutable image ID")
    with approved_docker(engine, daemon) as docker:
        source = docker_object(docker.require("GET", f"{image_path(image_id)}/json", 200))
        if source.get("Id") != image_id:
            raise ValueError("Cannot verify the publication source on the approved daemon")
        status, body = docker.request_result("GET", f"{image_path(target)}/json")
        if status == 200:
            raise TagOccupied("The target tag already exists; publication was not attempted")
        if not _image_missing(target, status, body):
            raise ValueError("Cannot confirm the target tag is absent on the approved daemon")
        parameters = urlencode({"repo": repository, "tag": tag})
        docker.require("POST", f"{image_path(image_id)}/tag?{parameters}", 201)


@dataclass(frozen=True)
class PinnedDockerTarget:
    engine: DockerEngine
    daemon: str

    @classmethod
    def current(cls) -> PinnedDockerTarget:
        engine = DockerEngine.current(interactive=False)
        return cls(engine, engine.identity())

    def verify_current(self) -> None:
        if self != self.current():
            raise ValueError("The Docker daemon changed; reload the runtime review")


def capture_docker_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=15)


class PinnedBuildDocker:
    """Use CLI observations until a build requires direct, daemon-checked access."""

    def __init__(
        self,
        target: PinnedDockerTarget,
        capture: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.target = target
        self._capture = capture or capture_docker_command
        self._bound = False

    def require_direct_access(self) -> None:
        with approved_docker(self.target.engine, self.target.daemon) as docker:
            docker.require("GET", "/_ping", 200)
            if docker.sock is None:
                raise ValueError("The Docker daemon does not keep the approved connection open")
        self._bound = True

    def capture(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[:2] != ["sudo", "docker"]:
            raise ValueError("Unexpected command for the reviewed Docker daemon")
        if self._bound:
            return capture_bound_image(self.target.engine, self.target.daemon, command)
        if command[2:4] != ["image", "inspect"]:
            raise ValueError("Docker mutation requires direct access to the approved daemon")
        return self._capture(self.target.engine.argv(*command[2:]))

    def retire_temporary_image(self, reference: str, image_id: str) -> None:
        if not self._bound or not re.fullmatch(r"llm-recipes-build:[a-f0-9]{32}", reference):
            raise ValueError("Invalid temporary image retirement request")
        path = image_path(reference)
        with approved_docker(self.target.engine, self.target.daemon) as docker:
            observed = docker_object(docker.require("GET", f"{path}/json", 200))
            if observed.get("Id") != image_id:
                raise ValueError("The temporary runtime image changed; refusing to retire it")
            docker.require("DELETE", path, 200)

    def command(
        self, command: list[str], directory: Path
    ) -> tuple[Literal["build", "publish"], tuple[str, ...]]:
        if not self._bound:
            raise ValueError("Docker mutation requires direct access to the approved daemon")
        self.target.verify_current()
        if command[:3] == ["sudo", "docker", "build"]:
            return "build", ("docker", "--host", self.target.engine.endpoint, *command[2:])
        if command[:4] == ["sudo", "docker", "image", "tag"]:
            return "publish", (
                sys.executable,
                str(Path(__file__).resolve()),
                self.target.engine.endpoint,
                self.target.daemon,
                str(directory),
                *command[-2:],
            )
        raise ValueError("Unexpected pinned preparation command")


if __name__ == "__main__":
    endpoint, expected_daemon, job_path, source_id, target_tag = sys.argv[1:]
    try:
        publish_image(
            DockerEngine(endpoint, interactive=False), expected_daemon, source_id, target_tag
        )
    except TagOccupied as error:
        SkippedPublication(endpoint, expected_daemon, source_id, target_tag).record(Path(job_path))
        print(error, file=sys.stderr)
        raise SystemExit(TAG_OCCUPIED) from error
    except ValueError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from error
