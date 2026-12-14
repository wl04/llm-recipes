import json
import os
from pathlib import Path
from unittest.mock import Mock

import launch
import pytest
from docker_endpoint import DockerEngine
from serving_engines import (
    engine_observations,
    pending_serving_create,
    remember_serving_engine,
    serving_creations,
)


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


def test_engine_observations_rejects_a_modified_daemon_claim(
    tmp_path: Path, engines: dict[str, str]
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    remember_serving_engine(tmp_path, engine, "daemon-a")
    (claim,) = (tmp_path / "serving-engines").glob("*.json")
    claim.write_bytes(claim.read_bytes() + b"\n")

    with pytest.raises(ValueError, match="does not match its identity"):
        engine_observations(tmp_path, engine)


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


@pytest.mark.parametrize("present", [True, False])
def test_reconcile_serving_create_retires_only_positive_evidence(
    tmp_path: Path,
    engines: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    present: bool,
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    identity = "a" * 64
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    with (
        pytest.raises(KeyboardInterrupt),
        pending_serving_create(tmp_path, engine, "daemon-a") as operation,
    ):
        raise KeyboardInterrupt
    observations = serving_creations(tmp_path)
    assert [item.operation for item in observations] == [operation]

    def observe(actual: DockerEngine, *args: str) -> str:
        assert actual == engine
        if args[:2] == ("container", "ls"):
            assert f"label=io.llm-recipes.serve-creation={operation}" in args
            return identity if present else ""
        assert args[:2] == ("container", "inspect")
        assert args[-1] == identity
        return f"{identity} {operation}"

    monkeypatch.setattr(DockerEngine, "observe", observe)

    code = launch.main(["recover", operation, "--serving", "--json"])

    response = json.loads(capsys.readouterr().out)
    assert response["operation"] == operation
    if present:
        assert code == 0
        assert response["container_id"] == identity
        assert not serving_creations(tmp_path)
    else:
        assert code == 1
        assert "Cannot establish what Docker created" in response["error"]
        assert serving_creations(tmp_path) == observations


def test_recover_retires_failed_creation_when_operator_confirms_and_daemon_is_empty(
    tmp_path: Path,
    engines: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    with (
        pytest.raises(RuntimeError, match="create conflict"),
        pending_serving_create(tmp_path, engine, "daemon-a") as operation,
    ):
        raise RuntimeError("create conflict")
    monkeypatch.setattr(DockerEngine, "observe", Mock(return_value=""))

    code = launch.main(["recover", operation, "--serving", "--confirm-not-created", "--json"])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["container_id"] is None
    assert not serving_creations(tmp_path)


def test_recover_preserves_failed_creation_record_when_daemon_has_a_match(
    tmp_path: Path,
    engines: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    with (
        pytest.raises(RuntimeError, match="create conflict"),
        pending_serving_create(tmp_path, engine, "daemon-a") as operation,
    ):
        raise RuntimeError("create conflict")
    monkeypatch.setattr(DockerEngine, "observe", Mock(return_value="a" * 64))

    code = launch.main(["recover", operation, "--serving", "--confirm-not-created", "--json"])

    assert code == 1
    assert "found a matching container" in json.loads(capsys.readouterr().out)["error"]
    assert [item.operation for item in serving_creations(tmp_path)] == [operation]


def test_serving_creations_keeps_listing_when_one_creation_completes_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = DockerEngine("unix:///first.sock", interactive=False)
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt), pending_serving_create(tmp_path, engine, "daemon-a"):
            raise KeyboardInterrupt
    completed, retained = serving_creations(tmp_path)
    directory = tmp_path / "serving-engines"
    (completed_file,) = directory.glob(f"*.{completed.operation}.creating")
    list_directory = os.listdir

    def list_then_finish(descriptor: int) -> list[str]:
        names = list_directory(descriptor)
        completed_file.unlink()
        return names

    monkeypatch.setattr(os, "listdir", list_then_finish)

    assert serving_creations(tmp_path) == (retained,)


def test_jobs_reports_unresolved_serving_creation_in_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    endpoint = "unix:///first.sock"
    with (
        pytest.raises(KeyboardInterrupt),
        pending_serving_create(
            tmp_path, DockerEngine(endpoint, interactive=False), "daemon-a"
        ) as operation,
    ):
        raise KeyboardInterrupt

    code = launch.main(["jobs", "--serving", "--json"])

    assert code == 0
    assert json.loads(capsys.readouterr().out) == [
        {"schema_version": 1, "operation": operation, "endpoint": endpoint, "daemon": "daemon-a"}
    ]


def test_pending_device_probe_leaves_no_permanent_daemon_claim_when_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serving_engines import pending_device_probe, serving_creations

    probe = DockerEngine("unix:///probe.sock", interactive=False)
    active = DockerEngine("unix:///active.sock", interactive=False)
    with pending_device_probe(tmp_path, probe, "probe-daemon"):
        assert len(serving_creations(tmp_path)) == 1

    def identity(engine: DockerEngine) -> str:
        assert engine == active
        return "active-daemon"

    monkeypatch.setattr(DockerEngine, "identity", identity)
    assert engine_observations(tmp_path, active) == ((active, "active-daemon"),)
    assert not serving_creations(tmp_path)


def test_pending_device_probe_retains_recovery_evidence_when_stop_is_uncertain(
    tmp_path: Path,
) -> None:
    from serving_engines import pending_device_probe, serving_creations

    probe = DockerEngine("unix:///probe.sock", interactive=False)
    with (
        pytest.raises(ValueError, match="stop unknown"),
        pending_device_probe(tmp_path, probe, "probe-daemon") as operation,
    ):
        raise ValueError("stop unknown")

    assert serving_creations(tmp_path)[0].operation == operation
    with pytest.raises(ValueError, match="Unresolved"):
        engine_observations(tmp_path, probe)
