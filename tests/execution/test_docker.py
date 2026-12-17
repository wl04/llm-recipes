from collections import deque

import pytest

from llm_recipes.application.diagnostics import Doctor
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.processes import Result

SUDO_VERSION = Result(0, "Sudo version 1.9.17p2\n")
SUDO_RS_VERSION = Result(0, "sudo-rs 0.2.14-1ubuntu4.2\n")
INFO = Result(0, "daemon-a 28.1.0\n")
DENIED = Result(1, err="permission denied while trying to connect to the Docker daemon socket")
PROMPT = Result(1, err="sudo: a password is required\n")
IMAGE = "sha256:" + "a" * 64
ID = "b" * 64
SOCKET = "unix:///run/docker.sock"
PREFIX = ("/usr/bin/docker", "--config", "/proc/self", "--host", SOCKET)
CACHED = ("/usr/bin/sudo", "-n", "-N", "--")


class Script:
    def __init__(self, *results: Result) -> None:
        self.results = deque(results)
        self.sudo_version = SUDO_VERSION
        self.commands: list[tuple[str, ...]] = []
        self.foreground: list[tuple[str, ...]] = []

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        self.commands.append(argv)
        if foreground:
            self.foreground.append(argv)
        if argv == ("/usr/bin/sudo", "-V"):
            return self.sudo_version
        return self.results.popleft()


def test_access_uses_direct_route_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    run = Script(INFO)

    engine = Docker(run, SOCKET).access()

    assert engine.endpoint == SOCKET
    assert engine.daemon == "daemon-a"
    assert engine.route == "direct"
    assert run.commands == [(*PREFIX, "info", "--format", "{{.ID}} {{.ServerVersion}}")]


@pytest.mark.parametrize(
    ("endpoint", "context"),
    [("tcp://example", "default"), ("unix:///tmp/docker.sock", "default"), (SOCKET, "other")],
)
def test_access_refuses_untrusted_target_before_probe(endpoint: str, context: str) -> None:
    run = Script()

    with pytest.raises(Problem) as error:
        Docker(run, endpoint, context).access()

    assert error.value.reason == Reason.UNSUPPORTED
    assert not run.commands


def test_image_pins_cached_route_and_full_id_when_direct_denied() -> None:
    run = Script(DENIED, INFO, INFO, Result(0, IMAGE), INFO)
    docker = Docker(run, SOCKET)
    engine = docker.access()

    assert docker.image(engine, "runtime:latest") == IMAGE
    assert engine.route == "cached"
    elevated = [cmd for cmd in run.commands if cmd[1] == "-n"]
    assert len(elevated) == 4
    assert all(cmd[: len(PREFIX + CACHED)] == CACHED + PREFIX for cmd in elevated)
    assert not run.foreground


def test_check_does_not_challenge_when_grant_absent() -> None:
    run = Script(DENIED, PROMPT)
    doctor = Doctor(lambda *_: (Docker(run).check(),))

    (finding,) = doctor.diagnose("system")

    assert finding.reason == Reason.INTERACTIVE
    assert not run.foreground
    assert run.commands[-1][:4] == CACHED


def test_authenticate_only_challenges_after_rechecking_blocked_access() -> None:
    run = Script(DENIED, PROMPT, Result(0), DENIED, INFO)

    engine = Docker(run).authenticate()

    assert engine.route == "cached"
    assert run.foreground == [("/usr/bin/sudo", "-v")]


def test_check_reports_foreground_authentication_when_sudo_rs_needs_a_grant() -> None:
    run = Script(DENIED, Result(1, err="sudo: interactive authentication is required\n"))
    run.sudo_version = SUDO_RS_VERSION
    doctor = Doctor(lambda *_: (Docker(run).check(),))

    (finding,) = doctor.diagnose("system")

    assert finding.reason == Reason.INTERACTIVE
    assert run.commands[-1][:3] == ("/usr/bin/sudo", "-n", "--")
    assert not run.foreground


def test_authenticate_refuses_sudo_policy_denial_without_challenge() -> None:
    run = Script(DENIED, Result(1, err="sudo: user is not allowed to execute the command\n"))
    run.sudo_version = SUDO_RS_VERSION

    with pytest.raises(Problem) as error:
        Docker(run).authenticate()

    assert error.value.reason == Reason.DENIED
    assert run.commands[-1][:3] == ("/usr/bin/sudo", "-n", "--")
    assert not run.foreground


def test_access_preserves_timestamp_when_system_switches_from_sudo_rs_to_traditional() -> None:
    run = Script(DENIED, INFO, DENIED, PROMPT)
    run.sudo_version = SUDO_RS_VERSION
    docker = Docker(run)
    assert docker.access().route == "cached"
    assert run.commands[-1][:3] == ("/usr/bin/sudo", "-n", "--")
    run.sudo_version = SUDO_VERSION

    with pytest.raises(Problem) as error:
        docker.access()

    assert error.value.reason == Reason.INTERACTIVE
    assert run.commands[-1][:4] == CACHED
    assert not run.foreground


def test_inventory_fails_without_retargeting_when_daemon_changes() -> None:
    run = Script(INFO, INFO, Result(0, ID), Result(0, "other 28.1.0"))
    docker = Docker(run)
    engine = docker.access()

    with pytest.raises(Problem) as error:
        docker.inventory(engine)

    assert error.value.reason == Reason.CHANGED


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (Result(1, err="unavailable: secret"), Reason.UNAVAILABLE),
        (Result(0, "short"), Reason.FAILED),
        (Result(1, err="permission denied"), Reason.DENIED),
    ],
)
def test_inventory_never_returns_empty_when_read_fails(result: Result, reason: Reason) -> None:
    run = Script(INFO, INFO, result, INFO)
    docker = Docker(run)
    engine = docker.access()

    with pytest.raises(Problem) as error:
        docker.inventory(engine)

    assert error.value.reason == reason
    assert "secret" not in str(error.value)
    assert not run.foreground


def test_image_reports_missing_without_pull_when_offline_cache_empty() -> None:
    run = Script(
        INFO, INFO, Result(1, err="Error response from daemon: No such image: runtime"), INFO
    )
    docker = Docker(run)

    with pytest.raises(Problem) as error:
        docker.image(docker.access(), "runtime")

    assert error.value.reason == Reason.MISSING
    assert error.value.resource == "runtime"
    assert all("pull" not in cmd for cmd in run.commands)


def test_access_retains_denial_when_cached_helper_missing() -> None:
    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/sudo":
            raise Problem(Reason.MISSING, "Missing executable")
        return DENIED

    with pytest.raises(Problem) as error:
        Docker(run).access()

    assert error.value.reason == Reason.DENIED


def test_authenticate_skips_challenge_when_direct_access_restored() -> None:
    run = Script(INFO)

    assert Docker(run).authenticate().route == "direct"
    assert not run.foreground


def test_image_rejects_embedded_credentials_before_invoking_cli() -> None:
    run = Script(INFO)
    docker = Docker(run)
    engine = docker.access()

    with pytest.raises(Problem) as error:
        docker.image(engine, "user:private@registry/repo")

    assert error.value.reason == Reason.INVALID
    assert "private" not in error.value.resource
    assert len(run.commands) == 1
