import json
import os
import stat
import sys
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.consumer import Consumer

_ATTEMPT = "a" * 32
_PYTHON = (sys.executable, "-I", "-S", "-c")
_SLEEP = """
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path('pid').write_text(str(os.getpid()))
Path('pid').rename('ready')
time.sleep(10)
"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    attempt = reports / _ATTEMPT
    attempt.mkdir(mode=0o700)
    return attempt


def not_cancelled() -> bool:
    return False


def guard() -> None:
    pass


def test_run_preserves_arguments_and_isolates_process_for_approved_command(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("API_KEY", "synthetic")
    monkeypatch.setenv("HTTP_PROXY", "synthetic")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    script = """
import json, os, sys
from pathlib import Path
print('private stdout')
print('private stderr', file=sys.stderr)
Path('results.json').write_text(json.dumps([
    sys.argv[1:], str(Path.cwd()), os.getsid(0) == os.getpid(), sys.stdin.read(), dict(os.environ)
]))
sys.exit(17)
"""
    arguments = ("two words", "", "$(touch escaped)", "--out", "results.json")

    code = Consumer(tmp_path).run((*_PYTHON, script, *arguments), root, not_cancelled, guard)

    assert code == 17
    assert capfd.readouterr() == ("", "")
    output = root / "results.json"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    argv, cwd, session_leader, stdin, env = json.loads(output.read_text())
    assert (argv, cwd, session_leader, stdin) == (list(arguments), str(root), True, "")
    assert env["HOME"] == "/nonexistent"
    assert env["PATH"] == "/nonexistent"
    assert env.keys() <= {"HOME", "PATH", "LC_ALL", "LC_CTYPE"}


def test_run_limits_files_when_tool_exceeds_report_budget(tmp_path: Path, root: Path) -> None:
    script = """
import errno
with open('results.json', 'wb') as stream:
    stream.seek(16 << 20)
    try:
        stream.truncate(stream.tell() + 1)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise SystemExit(42)
"""

    code = Consumer(tmp_path).run((*_PYTHON, script), root, not_cancelled, guard)

    assert code == 42
    assert (root / "results.json").stat().st_size == 0


@pytest.mark.parametrize("argv", [(), ("python",), ("/bad\0name",), ("/nonexistent/tool",)])
def test_run_refuses_dispatch_for_invalid_executable(
    tmp_path: Path, root: Path, argv: tuple[str, ...]
) -> None:
    with pytest.raises(Problem) as error:
        Consumer(tmp_path).run(argv, root, not_cancelled, guard)

    assert error.value.reason == Reason.FAILED
    assert not tuple(root.iterdir())


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_run_refuses_dispatch_for_invalid_timeout(
    tmp_path: Path, root: Path, timeout: float
) -> None:
    with pytest.raises(Problem) as error:
        Consumer(tmp_path, timeout).run((*_PYTHON, "pass"), root, not_cancelled, guard)

    assert error.value.reason == Reason.FAILED


@pytest.mark.parametrize("issue", ["foreign", "public", "link", "file", "dangling"])
def test_run_refuses_dispatch_for_unsafe_report_destination(
    tmp_path: Path, root: Path, issue: str
) -> None:
    if issue == "foreign":
        root = tmp_path / _ATTEMPT
        root.mkdir(mode=0o700)
    elif issue == "public":
        root.parent.chmod(0o755)
    elif issue == "link":
        original = root.rename(tmp_path / "original")
        root.symlink_to(original, target_is_directory=True)
    elif issue == "file":
        (root / "results.json").touch()
    else:
        (root / "results.json").symlink_to(tmp_path / "missing")

    with pytest.raises(Problem) as error:
        Consumer(tmp_path).run((*_PYTHON, "open('ran', 'w').close()"), root, not_cancelled, guard)

    assert error.value.reason == Reason.FAILED
    assert not (root / "ran").exists()


@pytest.mark.parametrize("issue", ["missing", "replaced", "permissions", "link"])
def test_require_idle_refuses_reacquisition_when_data_identity_changes(
    tmp_path: Path, issue: str
) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    consumer = Consumer(data)
    consumer.require_idle()
    original = data.rename(tmp_path / "original")
    if issue == "replaced":
        data.mkdir(mode=0o700)
    elif issue == "permissions":
        original.rename(data).chmod(0o750)
    elif issue == "link":
        data.symlink_to(original, target_is_directory=True)

    with pytest.raises(Problem) as error:
        consumer.require_idle()

    assert error.value.reason == Reason.UNCERTAIN


@pytest.mark.parametrize("issue", ["guard", "cancelled", "stale", "replaced"])
def test_run_skips_launch_when_final_precondition_fails(
    tmp_path: Path, root: Path, issue: str
) -> None:
    def check() -> None:
        if issue == "guard":
            raise Problem(Reason.CHANGED, "Service changed")
        if issue == "stale":
            (root / "results.json").touch()
        if issue == "replaced":
            root.rename(tmp_path / "old")
            root.mkdir(mode=0o700)

    with pytest.raises(Problem) as error:
        Consumer(tmp_path).run(
            (*_PYTHON, "open('ran', 'w').close()"), root, lambda: issue == "cancelled", check
        )

    assert error.value.reason == (Reason.CHANGED if issue == "guard" else Reason.FAILED)
    assert not (root / "ran").exists()
    assert not (tmp_path / "old" / "ran").exists()


@pytest.mark.parametrize("issue", ["guard", "cancelled", "timeout", "permissions"])
def test_run_reaps_child_before_propagating_interruption(
    tmp_path: Path, root: Path, issue: str
) -> None:
    ready = root / "ready"

    def check() -> None:
        if ready.exists():
            if issue == "guard":
                raise Problem(Reason.CHANGED, "Instance changed")
            if issue == "permissions":
                tmp_path.chmod(0o750)

    def cancelled() -> bool:
        return issue == "cancelled" and ready.exists()

    expected = {"guard": Reason.CHANGED, "permissions": Reason.UNCERTAIN}
    with pytest.raises(Problem) as error:
        Consumer(tmp_path, timeout=1).run((*_PYTHON, _SLEEP), root, cancelled, check)

    assert error.value.reason == expected.get(issue, Reason.FAILED)
    with pytest.raises(ChildProcessError):
        os.waitpid(int(ready.read_text()), os.WNOHANG)
    tmp_path.chmod(0o700)
    Consumer(tmp_path).require_idle()
