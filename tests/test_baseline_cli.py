"""The command line: managed runs, render, argument validation, and output."""

import json
import shlex
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import generate_configurations as generator
import paths
import pytest
from baseline import cli, host, lifecycle, schema
from baseline.schema import ExitCode
from fake_server import FakeServer
from launcher import LaunchOptions, Recipe, discover_recipes
from local_artifacts import inventory_removal
from test_baseline_lifecycle import CONTAINER_ID, FakeDocker, done, make_control
from test_baseline_runner import SUITE, FakeControl
from test_baseline_sources import make_cgroup

ROOT = Path(__file__).resolve().parents[1]
RECIPE = "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"


class Managed:
    """Replaces the container control with a fake and records how it was built."""

    def __init__(self, tmp_path: Path, server: FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
        self.control = FakeControl(tmp_path, server)
        self.options: list[LaunchOptions] = []

        def factory(recipe: Recipe, options: LaunchOptions, **kwargs: Any) -> FakeControl:
            self.options.append(options)
            return self.control

        monkeypatch.setattr(cli, "ContainerControl", factory)
        monkeypatch.setattr(cli, "refresh_sudo_ticket", lambda: None)


def managed_argv(tmp_path: Path, server: FakeServer, *extra: str, name: str = "run") -> list[str]:
    port = server.base_url.rsplit(":", 1)[1]
    return ["run", RECIPE, "--output", str(tmp_path / name), "--port", port, "--no-gpu", *extra]


def run_managed(
    tmp_path: Path, server: FakeServer, monkeypatch: pytest.MonkeyPatch, *extra: str
) -> tuple[int, Managed]:
    managed = Managed(tmp_path, server, monkeypatch)
    return cli.main(managed_argv(tmp_path, server, *extra), suite=SUITE), managed


def test_run_baseline_refreshes_sudo_ticket_once_before_noninteractive_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    with FakeServer() as server:
        control = FakeControl(tmp_path, server)

        def control_factory(recipe: Recipe, options: LaunchOptions, **kwargs: Any) -> FakeControl:
            order.append("control")
            return control

        monkeypatch.setattr(cli, "ContainerControl", control_factory)
        monkeypatch.setattr(cli, "refresh_sudo_ticket", lambda: order.append("refresh"))

        code = cli.main(managed_argv(tmp_path, server), suite=SUITE)

    assert code == ExitCode.OK
    assert order == ["refresh", "control"]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("complete", ExitCode.OK),
        ("interrupted", ExitCode.INTERRUPTED),
        ("revoked", ExitCode.CHECKS_FAILED),
    ],
)
def test_managed_run_renews_cleanup_authorization_during_workloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, expected: ExitCode
) -> None:
    now = 0.0
    expires_at = 60.0
    attempted = threading.Event()
    workers: set[threading.Thread] = set()

    def renew(command: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal expires_at
        assert command == ["sudo", "-n", "-v"]
        workers.add(threading.current_thread())
        current_time = now
        if current_time == 0:
            return done()
        if outcome != "revoked":
            expires_at = current_time + 60
        attempted.set()
        return done(code=1, error="sudo credentials revoked") if outcome == "revoked" else done()

    class TicketedDocker(FakeDocker):
        def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
            if now >= expires_at:
                return done(code=1, error="sudo credentials expired")
            return super().__call__(command)

    def progress(message: str) -> None:
        nonlocal now
        checkpoint = "Warming up the server" if outcome == "interrupted" else "Stopping the server"
        if message != checkpoint:
            return
        now = 45
        attempted.wait(1)
        now = 90
        if outcome == "interrupted":
            raise KeyboardInterrupt

    make_cgroup(tmp_path / "cg")
    docker = TicketedDocker()
    control = make_control(tmp_path, docker)
    monkeypatch.setattr(cli, "ContainerControl", lambda *args, **kwargs: control)
    monkeypatch.setattr(cli, "refresh_sudo_ticket", lambda: None)
    monkeypatch.setattr(cli, "_progress", progress)
    original_run = host.run_command

    def run(command: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        if command == ["sudo", "-n", "-v"]:
            return renew(command)
        return original_run(command, timeout)

    monkeypatch.setattr(host, "run_command", run)
    monkeypatch.setattr(lifecycle, "SUDO_TICKET_RENEW_INTERVAL_S", 0.01, raising=False)

    with FakeServer() as server:
        code = cli.main(managed_argv(tmp_path, server), suite=SUITE)

    output = tmp_path / "run"
    meta = json.loads((output / "meta.json").read_text())
    assert attempted.is_set()
    assert all(not worker.is_alive() for worker in workers)
    assert code == expected
    if outcome == "revoked":
        stop_hint = f"sudo docker --host unix:///fixture.sock stop {CONTAINER_ID}"
        assert stop_hint in " ".join(meta["problems"])
        assert (output / "requests.jsonl").stat().st_size > 0
    else:
        stop = ["container", "stop", CONTAINER_ID]
        assert any(command[-3:] == stop for command in docker.commands)


def test_managed_run_refuses_output_when_selection_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recipe = discover_recipes(ROOT / "recipes")[RECIPE]
    replacement = replace(recipe, image="local:replacement")
    snapshots = iter([{RECIPE: recipe}, {RECIPE: replacement}])
    output = tmp_path / "run"
    monkeypatch.setattr(cli, "discover_recipes", lambda _: next(snapshots))

    with FakeServer() as server:
        code = cli.main(managed_argv(tmp_path, server, "--output", str(output)), suite=SUITE)

    assert code == ExitCode.USAGE
    assert "Selection changed" in capsys.readouterr().err
    assert not output.exists()


def test_managed_run_writes_results_summary_and_raw_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "operator's run"
    with FakeServer() as server:
        code, _ = run_managed(tmp_path, server, monkeypatch, "--output", output.name)

    assert code == ExitCode.OK
    for name in ("meta.json", "requests.jsonl", "samples.jsonl", "results.json", "summary.md"):
        assert (output / name).is_file()
    document = json.loads((output / "results.json").read_text())
    schema.validate_results(document)
    assert [p["id"] for p in document["phases"]] == [
        "idle", "load", "settle", "loaded_idle", "unload", "after_unload"
    ]  # fmt: skip
    assert "## Baseline results" in (output / "summary.md").read_text()
    captured = capsys.readouterr()
    assert "Baseline written to" in captured.out
    assert shlex.split(captured.out.splitlines()[-1]) == [
        "python3",
        "scripts/run_baseline.py",
        "import",
        str(output),
    ]
    assert "[baseline]" in captured.err
    assert "[baseline]" not in captured.out


def test_managed_run_registers_its_output_for_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        code, _ = run_managed(tmp_path, server, monkeypatch)

    assert code == ExitCode.OK
    inventory = inventory_removal(paths.runtime_prefix(), paths.data_home(), RECIPE)
    assert any(item.path == tmp_path / "run" for item in inventory.artifacts)


def test_managed_run_passes_recipe_defaults_and_log_location_to_the_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_home = tmp_path / "data-home"
    monkeypatch.setenv(paths.DATA_HOME_ENV, str(data_home))
    with FakeServer() as server:
        _, managed = run_managed(tmp_path, server, monkeypatch)

    options = managed.options[0]
    assert (options.name, options.detached) == ("baseline", True)
    assert (options.context, options.draft, options.vision) == (131072, "on", "cpu")
    assert options.logs == (tmp_path / "run").resolve() / "server-logs"
    assert options.models == data_home.resolve()


def test_managed_run_applies_explicit_launch_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        _, managed = run_managed(
            tmp_path, server, monkeypatch, "--context", "32768", "--draft", "off", "--vision", "off"
        )

    options = managed.options[0]
    assert (options.context, options.draft, options.vision) == (32768, "off", "off")


def test_managed_run_records_launch_settings_and_host_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        run_managed(tmp_path, server, monkeypatch)

    meta = json.loads((tmp_path / "run" / "meta.json").read_text())
    assert meta["server"]["kind"] == "strata"
    assert meta["server"]["context_tokens"] == 131072
    assert meta["launch"]["vision"] == "cpu"
    assert meta["container"]["instance"] == "baseline"
    assert "uptime_s" in meta["boot"]["metrics"]
    assert meta["host"]["python"]
    assert meta["server"]["model"] == "test-model"
    assert meta["workload"]["image"].endswith("amdgpu-top.png")
    assert meta["workload"]["corpus_sha256"]


def test_managed_run_summary_is_current_for_the_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        run_managed(tmp_path, server, monkeypatch)

    _, before, after = generator.update_results_block(tmp_path / "run")

    assert before == after


def test_managed_run_stops_the_server_unless_asked_to_keep_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        _, managed = run_managed(tmp_path, server, monkeypatch, "--keep-running")

    assert managed.control.calls == ["preflight", "start"]


def test_managed_run_reports_a_failed_preflight_with_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with FakeServer() as server:
        managed = Managed(tmp_path, server, monkeypatch)
        managed.control.preflight_error = "Launcher instance(s) already running: coding"
        code = cli.main(managed_argv(tmp_path, server), suite=SUITE)

    meta = json.loads((tmp_path / "run" / "meta.json").read_text())
    captured = capsys.readouterr()
    assert code == ExitCode.PREFLIGHT_FAILED
    assert "already running" in meta["run"]["error"]
    assert "already running" in captured.err
    assert "Baseline failed" in captured.out
    assert "scripts/run_baseline.py import" not in captured.out
    assert (tmp_path / "run" / "results.json").is_file()


def test_default_output_is_resolved_from_the_models_directory_and_time() -> None:
    from datetime import datetime

    path = cli.default_output(Path("/data/models"), "my-recipe", datetime(2026, 11, 14, 13, 51))

    assert path == Path("/data/models/baselines/my-recipe/2026-11-14-1351")


@pytest.mark.parametrize(
    "operand", [RECIPE, "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs-rx-9070-xt-16-gb-vram"]
)
def test_run_without_output_writes_under_the_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operand: str
) -> None:
    data_home = tmp_path / "home" / "llm-recipes"
    data_home.mkdir(parents=True)
    monkeypatch.setenv(paths.DATA_HOME_ENV, str(data_home))
    with FakeServer() as server:
        Managed(tmp_path, server, monkeypatch)
        port = server.base_url.rsplit(":", 1)[1]
        code = cli.main(["run", operand, "--port", port, "--no-gpu"], suite=SUITE)

    runs = list((data_home / "baselines" / RECIPE).iterdir())
    assert code == ExitCode.OK
    assert len(runs) == 1
    assert json.loads((runs[0] / "results.json").read_text())["recipe"] == RECIPE


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["run", "no-such-recipe", "--output", "{out}"], "Unknown recipe"),
        (["run", RECIPE, "--output", "{out}", "--request-extra", "[1]"], "--request-extra"),
        (["run", RECIPE, "--output", "{out}", "--request-extra", "nope"], "--request-extra"),
        (["run", RECIPE, "--output", str(ROOT / "result")], "outside the repository"),
    ],
)
def test_run_rejects_invalid_arguments_with_usage_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    argv = [item.replace("{out}", str(tmp_path / "out")) for item in argv]

    code = cli.main(argv, suite=SUITE)

    assert code == ExitCode.USAGE
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "option",
    [
        ["--instance", "coding"],
        ["--base-url", "http://x"],
        ["--pid", "1"],
        ["--server-kind", "llama.cpp"],
        ["--yes"],
    ],
)
def test_run_rejects_unsupported_options_during_argument_parsing(
    option: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["run", RECIPE, *option], suite=SUITE)

    assert raised.value.code == 2
    assert f"unrecognized arguments: {option[0]}" in capsys.readouterr().err


def test_run_refuses_manifestless_recipe_before_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recipes = tmp_path / "recipes"
    (recipes / "unmanaged").mkdir(parents=True)
    output = tmp_path / "run"
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected interactive setup"))

    code = cli.main(["run", "unmanaged", "--output", str(output)], recipes=recipes)

    assert code == ExitCode.USAGE
    assert "Unknown recipe: unmanaged" in capsys.readouterr().err
    assert not output.exists()


def test_run_refuses_to_reuse_an_output_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "run").mkdir()
    with FakeServer() as server:
        code, managed = run_managed(tmp_path, server, monkeypatch)

    assert code == ExitCode.USAGE
    assert managed.control.calls == []


def test_run_refuses_to_create_output_while_removal_excludes_baseline_writers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lifecycle_locks import file_guard

    prefix = tmp_path / "runtime"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    with FakeServer() as server, file_guard(prefix / "locks/baseline-writers.lock", exclusive=True):
        code, managed = run_managed(tmp_path, server, monkeypatch)

    assert code == ExitCode.USAGE
    assert "Operation is busy" in capsys.readouterr().err
    assert not (tmp_path / "run").exists()
    assert managed.control.calls == []


def test_render_rebuilds_results_and_keeps_authored_summary_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer() as server:
        run_managed(tmp_path, server, monkeypatch)
    summary = tmp_path / "run" / "summary.md"
    summary.write_text(summary.read_text() + "\nMy own notes\n")
    (tmp_path / "run" / "results.json").unlink()

    code = cli.main(["render", str(tmp_path / "run")])

    assert code == ExitCode.OK
    document = json.loads((tmp_path / "run" / "results.json").read_text())
    assert [(check["id"], check["status"]) for check in document["functional"]] == [
        ("text", "pass"),
        ("tools", "pass"),
        ("vision", "pass"),
    ]
    assert "My own notes" in summary.read_text()


def test_render_rejects_a_directory_that_is_not_a_run(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    assert cli.main(["render", str(tmp_path / "empty")]) == ExitCode.USAGE


@pytest.mark.parametrize("explicit", [False, True])
def test_managed_tabbyapi_chooses_target_among_served_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    target = "qwen3.8-27b-exl3-3bpw"
    requested = "alternate" if explicit else target
    with FakeServer() as server:
        server.models = ["draft", target, "alternate"]
        Managed(tmp_path, server, monkeypatch)
        argv = managed_argv(tmp_path, server)
        argv[1] = "qwen3.8-27b-exl3"
        if explicit:
            argv.extend(["--model", requested])
        code = cli.main(argv, suite=SUITE)

    assert code == ExitCode.OK
    assert {request["model"] for request in server.requests} == {requested}
    thinking = [request["chat_template_kwargs"]["enable_thinking"] for request in server.requests]
    assert thinking.count(True) == 1
    assert thinking[-1] is True
