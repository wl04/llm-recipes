"""The headless evidence gate must not repair drift in CI."""

import subprocess
import sys
from pathlib import Path


def test_check_rejects_stale_and_missing_screenshots_without_writing(tmp_path: Path) -> None:
    stale = tmp_path / "logs.svg"
    stale.write_text("old")

    result = subprocess.run(
        [sys.executable, "-m", "scripts.generate_screenshots", "--check", "--output", tmp_path],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )

    assert result.returncode == 1
    assert "Regenerate" in result.stderr, result.stderr
    assert stale.read_text() == "old"
    assert {path.name for path in tmp_path.glob("*.svg")} == {"logs.svg"}
    for name in (
        "storage",
        "first-launch",
        "dashboard",
        "preparation",
        "running-job",
        "blocked",
        "logs",
        "result",
        "removal",
    ):
        assert f"{name}.svg" in result.stderr
