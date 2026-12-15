import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import LocalRunner, Result, installation_runner

_CHILD = """
import sys, time
from pathlib import Path
state = Path(sys.argv[1])
deadline = time.monotonic() + 10
(state / 'ready').touch()
while not (state / 'stop').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
(state / 'done').touch()
"""
_OWNER = """
import os, sys
from pathlib import Path
from llm_recipes.infrastructure.processes import LocalRunner, installation_runner
state = Path(sys.argv[1])
if sys.argv[2] == 'closed':
    os.closerange(0, 3)
def check():
    if (state / 'ready').exists():
        os._exit(23)
    return False
with installation_runner(state, LocalRunner(cancelled=check, timeout=8)) as run:
    run((sys.executable, '-I', '-S', '-c', sys.argv[3], str(state)))
"""


@pytest.mark.parametrize("stdio", ["open", "closed"])
def test_installation_runner_blocks_recovery_until_orphan_exits(tmp_path: Path, stdio: str) -> None:
    owner = subprocess.Popen(
        (sys.executable, "-I", "-c", _OWNER, str(tmp_path), stdio, _CHILD),
        cwd=tmp_path,
        env={"HOME": "/nonexistent"},
        stdin=subprocess.DEVNULL,
    )
    try:
        assert owner.wait(timeout=5) == 23
        assert (tmp_path / "ready").exists()

        with pytest.raises(Problem) as error, installation_runner(tmp_path, LocalRunner()):
            pytest.fail("Orphan still owns the installation")
        assert error.value.reason == Reason.UNCERTAIN
    finally:
        (tmp_path / "stop").touch()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=2)
        deadline = time.monotonic() + 5
        while True:
            try:
                with installation_runner(tmp_path, LocalRunner()):
                    if (tmp_path / "done").exists():
                        break
            except Problem as conflict:
                if conflict.reason != Reason.UNCERTAIN:
                    raise
            if time.monotonic() >= deadline:
                pytest.fail("Orphan did not finish and release the installation")
            time.sleep(0.01)


@pytest.mark.parametrize("unsafe", ["missing", "file", "mode", "link", "ancestor", "owner"])
def test_installation_runner_refuses_untrusted_state(
    tmp_path: Path, unsafe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    match unsafe:
        case "file":
            state.touch()
        case "mode":
            state.mkdir()
            state.chmod(0o750)
        case "link":
            state.symlink_to(tmp_path)
        case "ancestor":
            state.symlink_to(tmp_path)
            state = state / "real"
            state.mkdir(mode=0o700)
        case "owner":
            state.mkdir(mode=0o700)
            monkeypatch.setattr(os, "getuid", lambda: state.stat().st_uid + 1)

    with pytest.raises(Problem) as error, installation_runner(state, LocalRunner()):
        pytest.fail("Unsafe state admitted")

    assert error.value.reason == Reason.UNCERTAIN


def test_installation_runner_refuses_state_replaced_during_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    flock = fcntl.flock

    def replace_state(fd: int, operation: int) -> None:
        flock(fd, operation)
        state.rename(tmp_path / "previous")
        state.mkdir(mode=0o700)

    monkeypatch.setattr(fcntl, "flock", replace_state)

    with pytest.raises(Problem) as error, installation_runner(state, LocalRunner()):
        pytest.fail("Replaced state admitted")

    assert error.value.reason == Reason.UNCERTAIN


def test_installation_runner_excludes_contenders_with_injected_runner(tmp_path: Path) -> None:
    def fake(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        return Result(0, argv[0])

    with installation_runner(tmp_path, fake) as run:
        assert run(("probe",)) == Result(0, "probe")
        with pytest.raises(Problem) as error, installation_runner(tmp_path, fake):
            pytest.fail("Second installer admitted")
        assert error.value.reason == Reason.UNCERTAIN


def test_installation_runner_limits_inheritance_to_bound_commands(tmp_path: Path) -> None:
    runner = LocalRunner()
    probe = """
import sys
from pathlib import Path
print(any(fd.resolve() == Path(sys.argv[1]) for fd in Path('/proc/self/fd').iterdir()))
"""
    argv = (sys.executable, "-I", "-S", "-c", probe, str(tmp_path))

    with installation_runner(tmp_path, runner) as run:
        assert run(argv) == Result(0, "True\n")
        assert runner(argv) == Result(0, "False\n")
        assert run(argv) == Result(0, "True\n")

    with pytest.raises(Problem) as error:
        run(argv)
    assert error.value.reason == Reason.UNCERTAIN


def test_installation_runner_refuses_foreground_for_installer(tmp_path: Path) -> None:
    with (
        installation_runner(tmp_path, LocalRunner()) as run,
        pytest.raises(Problem) as error,
    ):
        run((sys.executable, "-I", "-S", "-c", "pass"), foreground=True)

    assert error.value.reason == Reason.INVALID


def test_installation_runner_preserves_cancellation_before_dispatch(tmp_path: Path) -> None:
    with (
        installation_runner(tmp_path, LocalRunner(cancelled=lambda: True)) as run,
        pytest.raises(Problem) as error,
    ):
        run(("/missing",))

    assert error.value.reason == Reason.BLOCKED
