import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.consumer import Consumer


@pytest.fixture
def attempt(tmp_path: Path) -> Path:
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    root = reports / ("b" * 32)
    root.mkdir(mode=0o700)
    return root


def test_run_refuses_process_creation_when_results_appear_during_guard(
    tmp_path: Path, attempt: Path
) -> None:
    def guard() -> None:
        (attempt / "results.json").touch()

    with patch.object(subprocess, "Popen") as launch, pytest.raises(Problem) as error:
        Consumer(tmp_path).run((sys.executable, "-c", "pass"), attempt, lambda: False, guard)

    assert error.value.reason == Reason.FAILED
    launch.assert_not_called()


def test_run_reports_uncertainty_when_exit_is_unconfirmed(tmp_path: Path, attempt: Path) -> None:
    with patch.object(subprocess, "Popen") as launch:
        child = launch.return_value
        child.returncode = None
        child.wait.side_effect = subprocess.TimeoutExpired("fake", 1)

        with pytest.raises(Problem) as error:
            Consumer(tmp_path, timeout=0.01).run(
                (sys.executable, "-c", "pass"), attempt, lambda: False, lambda: None
            )

    assert error.value.reason == Reason.UNCERTAIN
    child.kill.assert_called_once_with()
