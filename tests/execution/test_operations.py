import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.docker.policy import Launch
from llm_recipes.infrastructure.docker.receipt import Creation
from llm_recipes.infrastructure.processes import Result
from tests.execution.test_launch import ENGINE, GPU_A, ID, OP, Daemon
from tests.execution.test_launch import serving as serving


class Machine(Daemon):
    logs = "one\ntwo\nthree\n"
    errors = "stderr"
    matches = ID
    exit_code = 0
    drift = False

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        args = argv[9:]
        if args[:2] == ("container", "ls"):
            self.commands.append(args)
            assert args[-1] == f"label=llm-recipes.operation={OP}"
            return Result(0, self.matches)
        if args[:2] == ("container", "logs"):
            self.commands.append(args)
            if self.drift:
                self.id = "e" * 64
            return Result(0, self.logs, self.errors)
        return super().__call__(argv, foreground=foreground)


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


def test_creation_round_trips_verified_launch_across_restart(serving: Launch) -> None:
    expected = Creation(ENGINE, serving, ID)
    launch = dict(serving.step(ENGINE).inputs)

    restored = Creation.restore(str(launch["engine"]), str(launch["launch"]), OP, ID)

    assert restored == expected
    assert restored.instance == expected.instance
    edited = json.loads(str(launch["launch"]))
    edited["privileged"] = True
    with pytest.raises(Problem):
        Creation.restore(str(launch["engine"]), json.dumps(edited), OP, ID)


def test_recover_returns_one_matching_inspected_container_without_dispatch(
    machine: Machine,
    serving: Launch,
) -> None:
    docker = Docker(machine, ENGINE.endpoint)

    created = docker.recover(ENGINE, serving)

    assert created == Creation(ENGINE, serving, ID)
    assert not any(cmd[1] in ("start", "create", "stop") for cmd in machine.commands)


@pytest.mark.parametrize("case", ["empty", "ambiguous", "mismatch", "alias"])
def test_recover_refuses_missing_or_conflicting_container_evidence(
    machine: Machine,
    serving: Launch,
    case: str,
) -> None:
    docker = Docker(machine, ENGINE.endpoint)
    if case == "mismatch":
        machine.label = "other"
    else:
        machine.matches = {"empty": "", "ambiguous": ID + "\n" + ID, "alias": "short"}[case]

    with pytest.raises(Problem):
        docker.recover(ENGINE, serving)

    assert not any(cmd[1] in ("start", "create", "stop") for cmd in machine.commands)


def test_logs_bounds_exact_container_output_and_omits_sensitive_lines(
    machine: Machine,
    serving: Launch,
) -> None:
    docker = Docker(machine, ENGINE.endpoint)
    receipt = Creation(ENGINE, serving, ID)
    machine.logs = "old\n\x1b[31mphase\nAuthorization: Bearer mock-value\napi_key=private\n"

    rows = docker.logs(receipt, 4)

    assert rows == ("phase", "[redacted]", "[redacted]", "stderr")
    assert ("container", "logs", "--tail", "4", ID) in machine.commands
    for limit in (True, 0, 2001):
        with pytest.raises(Problem):
            docker.logs(receipt, limit)


@pytest.mark.parametrize(
    "line",
    [
        '{"access_token":"opaque-example"}',
        '{"headers":{"Cookie":"session=opaque-example"}}',
        "{'refreshToken' : 'opaque-example'}",
        r'event="{\"token\":\"opaque-example\"}"',
        '{"Set-Cookie" : "opaque-example"}',
    ],
)
def test_logs_redacts_structured_credentials_before_display(
    machine: Machine, serving: Launch, line: str
) -> None:
    docker = Docker(machine, ENGINE.endpoint)
    machine.logs = f"startup\n{line}\n42 tokens/s\n"

    rows = docker.logs(Creation(ENGINE, serving, ID), 4)

    assert rows == ("startup", "[redacted]", "42 tokens/s", "stderr")


@pytest.mark.parametrize(
    "record",
    [
        '{\n  "Cookie": [\n    "session=opaque-example"\n  ]\n}',
        '{"access_token":\n  "opaque-example"\n}',
        'headers: {\n "Set-Cookie": {\n  "name": "opaque-example"\n }\n}',
        '   "opaque-example",\n   "next"\n ]\n}',
        ' {"value":"opaque-example"},\n {"value":"next"}\n]',
        ' "opaque-example"',
        '"Cookie"\n :\n [\n  "opaque-example"',
        '"access_token":\r\n  \x1b[31m"opaque-example"\x1b[0m',
        '"token":\n\nopaque-example',
        '"token":\n  123456789\n}',
        '{"token":"part\u2028opaque-example"}',
        '"session=part\u0085opaque-example"',
        "Bearer\topaque-example",
    ],
)
@pytest.mark.parametrize("stderr", [False, True])
def test_logs_omit_sensitive_continuations_even_when_tail_starts_inside_record(
    machine: Machine, serving: Launch, record: str, stderr: bool
) -> None:
    docker = Docker(machine, ENGINE.endpoint)
    stream = record + "\n[INFO] loading\n42 tokens/s\n"
    machine.logs, machine.errors = ("", stream) if stderr else (stream, "")

    rows = docker.logs(Creation(ENGINE, serving, ID), 20)

    assert "opaque-example" not in "\n".join(rows)
    assert "123456789" not in "\n".join(rows)
    assert "[redacted]" in rows
    assert rows[-2:] == ("[INFO] loading", "42 tokens/s")


def test_logs_discards_read_if_target_changes_during_command(
    machine: Machine,
    serving: Launch,
) -> None:
    docker = Docker(machine, ENGINE.endpoint, gpus=lambda: (GPU_A,))
    machine.drift = True

    with pytest.raises(Problem) as error:
        docker.logs(Creation(ENGINE, serving, ID), 4)

    assert error.value.reason == Reason.CHANGED


def test_logs_rechecks_original_engine_and_does_not_switch_routes(
    machine: Machine,
    serving: Launch,
) -> None:
    docker = Docker(machine, ENGINE.endpoint)
    creation = Creation(replace(ENGINE, daemon="other"), serving, ID)

    with pytest.raises(Problem):
        docker.logs(creation, 1)

    assert not any(cmd[1] == "logs" for cmd in machine.commands)
