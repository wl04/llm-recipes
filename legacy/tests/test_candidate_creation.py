import json
import tempfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from candidate_creation import _socket_alias, candidate_builder
from docker_endpoint import DockerEngine
from pinned_docker import approved_docker
from test_pinned_runtime_jobs import LocalDocker, running_docker

ATTEMPT_LABEL = "io.llm-recipes.runtime-build.attempt=" + "d" * 32


class CreationDocker(LocalDocker):
    def __init__(self) -> None:
        super().__init__()
        self.existing: list[dict[str, str]] = []
        self.filters: list[str] = []

    def docker_request(self, method: str, url: str, payload: str) -> tuple[int, str]:
        parsed = urlsplit(url)
        if parsed.path == "/images/json":
            query = parse_qs(parsed.query)
            assert method == "GET"
            assert query["all"] == ["true"]
            self.filters.extend(json.loads(query["filters"][0])["label"])
            return 200, json.dumps(self.existing)
        return super().docker_request(method, url, payload)


@pytest.fixture
def builder_daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, CreationDocker]]:
    with tempfile.TemporaryDirectory(prefix="lr-creation-") as directory:
        endpoint = Path(directory) / "docker.sock"
        daemon = CreationDocker()
        monkeypatch.setattr(
            DockerEngine, "current", lambda **_: DockerEngine(f"unix://{endpoint}", False)
        )
        monkeypatch.setattr(DockerEngine, "identity", lambda _: daemon.daemon)
        with running_docker(str(endpoint), daemon):
            yield endpoint, daemon


def test_candidate_builder_keeps_original_listener_when_socket_path_is_replaced(
    builder_daemon: tuple[Path, CreationDocker],
) -> None:
    endpoint, daemon = builder_daemon

    with candidate_builder(enabled=True, attempt_label=ATTEMPT_LABEL) as builder:
        assert builder is not None
        descriptor = builder.socket_fd
        assert descriptor is not None
        endpoint.rename(endpoint.with_suffix(".original"))
        replacement = CreationDocker()
        replacement.daemon = "replacement-daemon"
        with running_docker(str(endpoint), replacement):
            pinned = DockerEngine(_socket_alias(descriptor), False)
            with approved_docker(pinned, daemon.daemon) as connection:
                assert connection.require("GET", "/_ping", 200) == "OK"
            with (
                pytest.raises(ValueError, match="daemon changed"),
                approved_docker(builder.engine, builder.daemon),
            ):
                pytest.fail("The original endpoint must no longer authorize Docker work")

    assert daemon.filters == [ATTEMPT_LABEL]
    assert not replacement.filters


def test_candidate_builder_does_not_attest_when_attempt_label_exists_before_build(
    builder_daemon: tuple[Path, CreationDocker],
) -> None:
    _, daemon = builder_daemon
    daemon.existing = [{"Id": "sha256:" + "d" * 64}]

    with candidate_builder(enabled=True, attempt_label=ATTEMPT_LABEL) as builder:
        assert builder is None

    assert daemon.filters == [ATTEMPT_LABEL]
