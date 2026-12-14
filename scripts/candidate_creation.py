"""Attest a standalone attempt without requiring attestation to build."""

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from urllib.parse import urlencode

from docker_endpoint import DockerEngine
from pinned_docker import BoundDocker, approved_docker

CREATION_RECEIPT = "candidate-creation.json"
PROOF_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


@dataclass(frozen=True)
class CandidateBuilder:
    engine: DockerEngine
    daemon: str
    connection: BoundDocker
    socket_fd: int | None

    def command(self, legacy: list[str]) -> tuple[str, ...]:
        if self.socket_fd is None:
            return tuple(legacy)
        return (
            sys.executable,
            __file__,
            str(self.socket_fd),
            *legacy[2:],
        )


def _socket_alias(descriptor: int) -> str:
    return f"unix:///proc/{os.getpid()}/fd/{descriptor}"


@contextmanager
def candidate_builder(*, enabled: bool, attempt_label: str) -> Iterator[CandidateBuilder | None]:
    with ExitStack() as stack:
        builder = None
        if enabled:
            try:
                engine = DockerEngine.current(interactive=False)
                daemon = engine.identity()
                descriptor = os.open(
                    engine.endpoint.removeprefix("unix://"), os.O_PATH | os.O_NOFOLLOW
                )
                stack.callback(os.close, descriptor)
                if not stat.S_ISSOCK(os.fstat(descriptor).st_mode):
                    raise ValueError("Candidate builder endpoint is not a Unix socket")
                pinned = DockerEngine(_socket_alias(descriptor), interactive=False)
                if pinned.identity() != daemon:
                    raise ValueError("Candidate builder changed while pinning its socket")
                connection = stack.enter_context(approved_docker(pinned, daemon))
                query = urlencode(
                    {"all": "true", "filters": json.dumps({"label": [attempt_label]})}
                )
                if json.loads(connection.require("GET", f"/images/json?{query}", 200)) != []:
                    raise ValueError("Cannot prove absence of the attempt label before building")
                builder = CandidateBuilder(engine, daemon, connection, descriptor)
            except PROOF_ERRORS:
                # A nonlocal or sudo-only daemon can still produce a normal build.
                pass
        yield builder


def valid_daemon_identity(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:-]{0,127}", value) is not None


if __name__ == "__main__":
    # The waiter passes the socket inode to this process. Keep the alias alive even if the
    # frontend exits or the socket name is replaced while Docker is still building.
    engine = DockerEngine(_socket_alias(int(sys.argv[1])), interactive=True)
    sys.exit(subprocess.call(engine.argv(*sys.argv[2:])))
