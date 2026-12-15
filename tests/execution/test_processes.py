import sys
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import LocalRunner


def test_run_preserves_arguments_and_strips_ambient_secrets_when_executing_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HF_TOKEN", "private")
    monkeypatch.setenv("DOCKER_HOST", "tcp://other")
    child = "import os,sys;print(sys.argv[1]);print(os.getenv('HF_TOKEN'),os.getenv('DOCKER_HOST'))"

    result = LocalRunner()((sys.executable, "-c", child, "$(not-a-command)"))

    assert result.code == 0
    assert result.out == "$(not-a-command)\nNone None\n"
    assert "not-a-command" not in repr(result)


def test_run_reports_missing_without_arguments_when_executable_absent(tmp_path: Path) -> None:
    with pytest.raises(Problem) as error:
        LocalRunner()((str(tmp_path / "absent"), "secret"))

    assert error.value.reason == Reason.MISSING
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("child", "detail"),
    [("print('x'*1024)", "limit"), ("import signal; signal.pause()", "timed out")],
)
def test_run_bounds_child_when_output_or_duration_exceeds_limit(child: str, detail: str) -> None:
    with pytest.raises(Problem, match=detail):
        LocalRunner(max_bytes=256, timeout=1)((sys.executable, "-c", child))


def test_run_stops_child_group_when_cancelled(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    stopped = tmp_path / "stopped"
    child = """
import os,signal,sys
from pathlib import Path
if os.fork():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.wait()
else:
    def stop(*args):
        Path(sys.argv[2]).touch()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    Path(sys.argv[1]).touch()
    signal.pause()
"""

    with pytest.raises(Problem, match="cancelled"):
        LocalRunner(cancelled=ready.exists, timeout=5)(
            (sys.executable, "-c", child, str(ready), str(stopped))
        )

    assert stopped.exists()
