import subprocess
import sys
from pathlib import Path


def test_discovery_includes_fresh_active_module_and_excludes_archive(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "pyproject.toml").write_bytes((root / "pyproject.toml").read_bytes())
    for name in ("tests", "legacy/tests"):
        directory = tmp_path / name
        directory.mkdir(parents=True)
        (directory / "test_fresh.py").write_text("def test_new_gate_case(): pass\n")

    result = subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "--collect-only", "-q"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
    )

    assert "tests/test_fresh.py::test_new_gate_case" in result.stdout
    assert "legacy/" not in result.stdout


def test_distribution_gate_rejects_disabled_assertions(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-O", root / "scripts/check_distribution.py"],
        env={"PATH": "", "HOME": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode != 0
    assert "requires assertions" in result.stderr
