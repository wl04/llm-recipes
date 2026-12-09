from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess

import pytest
import writer_intents
from lifecycle_locks import data_guard

IDENTITY = "a" * 64


def test_direct_writer_blocks_conflicts_while_a_container_survives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = tmp_path / "models"
    observed: list[str] = []

    def run(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        if command[2:4] == ["context", "inspect"]:
            return CompletedProcess(command, 0, "unix:///tmp/engine.sock\n")
        assert command[2:4] == ["--host", "unix:///tmp/engine.sock"]
        if "info" in command:
            return CompletedProcess(command, 0, "local-engine\n")
        with pytest.raises(ValueError, match="requires reconciliation"):
            writer_intents.require_no_writer_intents(models)
        observed.append(command[4])
        if command[4] == "create":
            assert "--rm" not in command
            return CompletedProcess(command, 0, IDENTITY + "\n")
        assert command[-2:] == ["--attach", IDENTITY]
        return CompletedProcess(command, 137)

    def retire(recipe: str, *, operation: str, **evidence: object) -> None:
        assert recipe == "example"
        assert evidence["expected"] == IDENTITY
        raise ValueError("Container remains active")

    monkeypatch.setattr("writer_intents.subprocess.run", run)
    monkeypatch.setattr(writer_intents, "retire_preparation_container", retire)

    with pytest.raises(ValueError, match="Container remains active"):
        writer_intents.run_direct_writer(models, "example", docker_command)

    assert observed == ["create", "container"]
    with pytest.raises(ValueError, match="requires reconciliation"):
        writer_intents.require_no_writer_intents(models)


def test_direct_writer_returns_attached_exit_status_when_container_is_retired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        if command[2:4] == ["context", "inspect"]:
            return CompletedProcess(command, 0, "unix:///tmp/engine.sock\n")
        if "info" in command:
            return CompletedProcess(command, 0, "local-engine\n")
        if command[4] == "create":
            return CompletedProcess(command, 0, IDENTITY + "\n")
        return CompletedProcess(command, 8)

    monkeypatch.setattr("writer_intents.subprocess.run", run)
    monkeypatch.setattr(writer_intents, "retire_preparation_container", lambda *_, **kw: None)

    status = writer_intents.run_direct_writer(tmp_path, "example", docker_command)

    assert status == 8
    writer_intents.require_no_writer_intents(tmp_path)


def test_direct_writer_preserves_exec_error_without_leaving_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(_command: list[str], **kwargs: object) -> CompletedProcess[str]:
        raise FileNotFoundError("sudo is unavailable")

    monkeypatch.setattr("writer_intents.subprocess.run", unavailable)

    with pytest.raises(FileNotFoundError, match="sudo is unavailable"):
        writer_intents.run_direct_writer(tmp_path, "example", docker_command)

    writer_intents.require_no_writer_intents(tmp_path)


def test_reconcile_writer_refuses_to_retire_while_launch_holds_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = "d" * 32 + "-direct"
    monkeypatch.setattr(
        writer_intents,
        "retire_preparation_container",
        lambda *_, **kw: pytest.fail("Retired writer"),
    )

    with (
        data_guard(tmp_path, exclusive=False),
        pytest.raises(ValueError, match="Operation is busy"),
    ):
        writer_intents.reconcile_writer(tmp_path, operation)


@pytest.mark.parametrize("same_daemon", [False, True])
def test_recover_direct_reports_reconciliation_for_recorded_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    same_daemon: bool,
) -> None:
    import json

    import launch

    operation = "f" * 32 + "-direct"
    directory = tmp_path / ".lifecycle-writers"
    directory.mkdir()
    intent = directory / f"{operation}.intent"
    intent.write_text("example\noriginal-engine\nunix:///tmp/recorded-engine.sock\n")
    daemon = "original-engine" if same_daemon else "other-engine"
    requests: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        assert command[:5] == ["sudo", "-n", "docker", "--host", "unix:///tmp/recorded-engine.sock"]
        requests.append(command[5:])
        if command[5] == "info":
            return CompletedProcess(command, 0, daemon + "\n")
        assert command[5:7] == ["container", "ls"]
        return CompletedProcess(command, 0, "")

    monkeypatch.setattr("writer_intents.subprocess.run", run)

    status = launch.main(["recover", operation, "--direct", "--models", str(tmp_path), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["reconciled"] is same_daemon
    assert payload["models"] == str(tmp_path)
    assert any(request[:2] == ["container", "ls"] for request in requests) == same_daemon
    assert intent.exists() != same_daemon
    assert status == (0 if same_daemon else 1)


def test_direct_writer_preserves_sudo_denial_status_and_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def denied(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        raise CalledProcessError(1, command, stderr="sudo: permission denied\n")

    monkeypatch.setattr("writer_intents.subprocess.run", denied)

    assert writer_intents.run_direct_writer(tmp_path, "example", docker_command) == 1
    assert capsys.readouterr().err == "sudo: permission denied\n"
    writer_intents.require_no_writer_intents(tmp_path)


def test_writer_gate_ignores_unpublished_intent_after_interruption(tmp_path: Path) -> None:
    directory = tmp_path / ".lifecycle-writers"
    directory.mkdir()
    (directory / ("." + "e" * 32 + "-direct.tmp")).touch()

    writer_intents.require_no_writer_intents(tmp_path)


@pytest.mark.parametrize("json_output", [False, True])
def test_recover_direct_reports_sudo_denial_without_clearing_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    json_output: bool,
) -> None:
    import json

    import launch

    operation = "f" * 32 + "-direct"
    directory = tmp_path / ".lifecycle-writers"
    directory.mkdir()
    intent = directory / f"{operation}.intent"
    intent.write_text("example\noriginal-engine\nunix:///tmp/recorded-engine.sock\n")
    diagnostic = "sudo: a password is required"

    def denied(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        assert command[:2] == ["sudo", "-n"]
        raise CalledProcessError(1, command, stderr=diagnostic + "\n")

    monkeypatch.setattr("writer_intents.subprocess.run", denied)
    args = ["recover", operation, "--direct", "--models", str(tmp_path)]
    if json_output:
        args.append("--json")

    status = launch.main(args)

    output = capsys.readouterr()
    assert status == 1
    assert intent.is_file()
    if json_output:
        assert json.loads(output.out)["error"] == diagnostic
        assert output.err == ""
    else:
        assert diagnostic in output.err
        assert output.out == ""


def docker_command(key: str) -> list[str]:
    return ["sudo", "docker", "run", "--rm", "--name", f"llm-recipes-prepare-{key}", "image"]
