import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest


@pytest.mark.parametrize("args", [("--help",), ("--version",), ("--json", "bad-input")])
def test_entry_points_match_outside_checkout(tmp_path: Path, args: tuple[str, ...]) -> None:
    cli = Path(sys.executable).with_name("llm-recipes")
    env = {"HOME": str(tmp_path), "PATH": ""}
    results = [
        subprocess.run(
            [*program, *args], cwd=tmp_path, env=env, text=True, capture_output=True, check=False
        )
        for program in ((str(cli),), (sys.executable, "-I", "-m", "llm_recipes"))
    ]

    first, second = results
    assert (first.returncode, first.stdout, first.stderr) == (
        second.returncode,
        second.stdout,
        second.stderr,
    )
    assert not list(tmp_path.iterdir())
    if "--json" in args:
        assert first.returncode == 2
        assert json.loads(first.stdout)["error"]["reason"] == "invalid"
        assert "bad-input" not in first.stdout
    else:
        assert first.returncode == 0
        assert "llm-recipes" in first.stdout
        if "--version" in args:
            assert version("llm-recipes") in first.stdout


def test_help_avoids_loading_services_when_run_in_process() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import llm_recipes.cli, sys; print(sorted(sys.modules))"],
        text=True,
        capture_output=True,
        check=True,
    )

    for module in ("textual", "sqlite3", "llm_recipes.bootstrap"):
        assert module not in result.stdout


def test_paths_accepts_machine_output_after_command(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-m", "llm_recipes", "paths", "--json"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert json.loads(result.stdout)["schema"] == 1
