"""Exercise gate selection with real pytest collection, independent of the launcher suite."""

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tests.lanes import LANES as CI_LANES

ROOT = Path(__file__).resolve().parents[1]
LANES = {
    "fast": "planning/test_policy.py",
    "integration": "database/test_store.py",
    "tui-services": "tui/instances/test_logs.py",
    "tui-resources": "tui/models/test_discovery.py",
    "tui-controls": "tui/settings/test_picker.py",
    "layout": "tui/shell/test_resize.py",
    "distribution": "releases/test_activation.py",
}


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    for path in LANES.values():
        module = tmp_path / "tests" / path
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("def test_case(): pass\n")
    (tmp_path / "tests/tui/models/test_mixed.py").write_text(
        "import pytest\n"
        "@pytest.mark.policy\ndef test_decision(): pass\n"
        "@pytest.mark.layout\n@pytest.mark.parametrize('width', [80, 120])\n"
        "def test_render(width): pass\n"
        "@pytest.mark.integration\ndef test_persist(): pass\n"
        "def test_click(): pass\n"
    )
    return tmp_path


def run_gate(suite: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.lanes", *args],
        cwd=suite,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def collect(suite: Path, lane: str) -> list[str]:
    result = run_gate(suite, "--collect-only", "--lane", lane)
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if line.startswith("tests/")]


def test_collection_assigns_each_case_once_across_all_ci_lanes(suite: Path) -> None:
    service_modules = ("tui/runtimes/test_versions.py", "tui/test_storage_setup.py")
    for path in service_modules:
        module = suite / "tests" / path
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("def test_journey(): pass\n")
    expected = Counter(collect(suite, "all"))

    selected = {lane: collect(suite, lane) for lane in LANES}

    assert len(expected) == 14
    for path in service_modules:
        assert f"tests/{path}::test_journey" in selected["tui-services"]
    assert Counter(case for cases in selected.values() for case in cases) == expected
    for lane, path in LANES.items():
        assert f"tests/{path}::test_case" in selected[lane]
    mixed = "tests/tui/models/test_mixed.py::"
    assert mixed + "test_decision" in selected["fast"]
    assert mixed + "test_click" in selected["tui-resources"]
    assert mixed + "test_persist" in selected["integration"]
    assert {mixed + "test_render[80]", mixed + "test_render[120]"} <= set(selected["layout"])
    assert set(collect(suite, "tui")) == {
        case for lane, cases in selected.items() if lane.startswith("tui-") for case in cases
    }


def test_collection_rejects_empty_lane_even_on_another_selector(suite: Path) -> None:
    (suite / "tests" / LANES["distribution"]).unlink()

    result = run_gate(suite, "--lane", "fast")

    assert result.returncode != 0
    assert "Empty" in result.stderr
    assert "distribution" in result.stderr


def test_collection_rejects_unassigned_test_in_new_area(suite: Path) -> None:
    module = suite / "tests/new_area/test_missing.py"
    module.parent.mkdir()
    module.write_text("def test_unassigned(): pass\n")

    result = run_gate(suite, "--lane", "all")

    assert result.returncode != 0
    assert "Unclassified" in result.stderr
    assert "test_missing.py" in result.stderr


def test_collection_rejects_overlapping_purposes_in_mixed_module(suite: Path) -> None:
    (suite / "tests/tui/models/test_ambiguous.py").write_text(
        "import pytest\n@pytest.mark.layout\n@pytest.mark.policy\ndef test_ambiguous(): pass\n"
    )

    result = run_gate(suite, "--lane", "all")

    assert result.returncode != 0
    assert "Conflicting" in result.stderr
    assert "test_ambiguous" in result.stderr


@pytest.mark.parametrize("lane", CI_LANES)
def test_lane_propagates_failure_from_its_own_cases(suite: Path, lane: str) -> None:
    (suite / "tests" / LANES[lane]).write_text("def test_regression(): assert False\n")

    result = run_gate(suite, "--lane", lane)

    assert result.returncode == 1
    assert "test_regression" in result.stdout


def test_collection_rejects_duplicate_node_ids(suite: Path) -> None:
    repeated = "tests/" + LANES["fast"]

    result = run_gate(suite, "--lane", "all", "tests", repeated, "--keep-duplicates")

    assert result.returncode != 0
    assert "Duplicate test" in result.stderr


def test_workflow_runs_every_required_lane_once_in_matrix() -> None:
    workflow = (ROOT / ".github/workflows/check.yml").read_text()

    # Keep the matrix in inline JSON so this check needs no YAML dependency.
    (matrix,) = [
        line.partition(":")[2] for line in workflow.splitlines() if line.strip().startswith("lane:")
    ]

    assert Counter(json.loads(matrix)) == Counter(CI_LANES)


@pytest.mark.parametrize("result", ["failure", "skipped", "cancelled", "", "success"])
def test_aggregate_requires_success_from_matrix(result: str) -> None:
    workflow = (ROOT / ".github/workflows/check.yml").read_text()
    aggregate = workflow.split("\n  checks:\n", 1)[1]
    assert "needs: lanes" in aggregate
    assert "if: ${{ always() }}" in aggregate
    assert "RESULT: ${{ needs.lanes.result }}" in aggregate
    (command,) = [line.split("run: ", 1)[1] for line in aggregate.splitlines() if "run: " in line]

    check = subprocess.run(["bash", "-eu", "-c", command], env={"RESULT": result}, check=False)

    assert (check.returncode == 0) == (result == "success")


@pytest.mark.parametrize("args", [("unknown",), ("fast", "layout"), ("",)])
def test_gate_rejects_invalid_selection_before_sync(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = subprocess.run(
        ["bash", ROOT / "scripts/check.sh", *args],
        cwd=tmp_path,
        env={"PATH": os.defpath},
        capture_output=True,
        check=False,
    )

    assert result.returncode == 2
    assert b"Usage:" in result.stderr


def test_gate_rejects_disabled_assertions_before_sync(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", ROOT / "scripts/check.sh", "fast"],
        cwd=tmp_path,
        env={"PYTHONOPTIMIZE": "1"},
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert b"assertions" in result.stderr


@pytest.mark.parametrize("skip", [False, True])
def test_summary_reports_case_timing_and_rejects_skips(suite: Path, skip: bool) -> None:
    report = suite / "gate.xml"
    if skip:
        (suite / "tests" / LANES["fast"]).write_text(
            "import pytest\n@pytest.mark.skip\ndef test_pending(): pass\n"
        )
    result = run_gate(suite, "--lane", "fast", f"--junitxml={report}")
    assert result.returncode == 0

    summary = subprocess.run(
        [sys.executable, ROOT / "scripts/gate_summary.py", "fast", report],
        capture_output=True,
        text=True,
        check=False,
    )

    assert (summary.returncode != 0) == skip
    assert "fast" in summary.stdout
    assert "2 cases" in summary.stdout
    assert "test_decision" in summary.stdout
    if skip:
        assert "skipped" in summary.stderr
