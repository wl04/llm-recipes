from pathlib import Path
from unittest.mock import Mock

import pytest
from docker_endpoint import DockerEngine
from serving_engines import engine_observations, remember_serving_engine


@pytest.fixture
def engines(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    observed = {"unix:///first.sock": "daemon-a", "unix:///other.sock": "daemon-b"}
    monkeypatch.setattr(DockerEngine, "identity", lambda engine: observed[engine.endpoint])
    return observed


def test_engine_observations_includes_the_launch_daemon_after_context_changes(
    tmp_path: Path, engines: dict[str, str]
) -> None:
    former = DockerEngine("unix:///first.sock", interactive=False)
    current = DockerEngine("unix:///other.sock", interactive=False)
    remember_serving_engine(tmp_path, former, "daemon-a")
    remember_serving_engine(tmp_path, former, "daemon-a")

    observations = engine_observations(tmp_path, current)

    assert observations == ((former, "daemon-a"), (current, "daemon-b"))


def test_remember_serving_engine_refuses_conflicting_claim_without_losing_original(
    tmp_path: Path, engines: dict[str, str]
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    remember_serving_engine(tmp_path, engine, "daemon-a")

    with pytest.raises(ValueError, match="daemon-a"):
        remember_serving_engine(tmp_path, engine, "replacement")

    assert engine_observations(tmp_path, engine) == ((engine, "daemon-a"),)


def test_engine_observations_refuses_absence_when_a_saved_daemon_is_replaced(
    tmp_path: Path, engines: dict[str, str]
) -> None:
    former = DockerEngine("unix:///first.sock", interactive=False)
    current = DockerEngine("unix:///other.sock", interactive=False)
    remember_serving_engine(tmp_path, former, "daemon-a")
    engines[former.endpoint] = "different-daemon"

    with pytest.raises(ValueError, match="daemon-a"):
        engine_observations(tmp_path, current)


def test_engine_observations_refuses_to_skip_a_redirected_registry(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "serving-engines").symlink_to(elsewhere, target_is_directory=True)
    current = Mock(spec=DockerEngine)

    with pytest.raises(ValueError, match="Redirected serving engine registry"):
        engine_observations(tmp_path, current)
