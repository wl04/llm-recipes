"""Test check-mode reporting without rendering the real gallery a second time."""

import sys
from pathlib import Path

import pytest

from scripts import generate_screenshots

SCREENS = {
    "storage",
    "first-launch",
    "dashboard",
    "preparation",
    "running-job",
    "blocked",
    "logs",
    "result",
    "removal",
}


def test_gallery_contains_all_required_screens_in_documentation() -> None:
    assert {p.stem for p in generate_screenshots.DEFAULT.glob("*.svg")} == SCREENS


def test_check_rejects_stale_and_missing_screenshots_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = tmp_path / "logs.svg"
    stale.write_text("old")
    extra = tmp_path / "orphan.svg"
    extra.write_text("not rendered")

    async def capture(_root: Path) -> dict[str, bytes]:
        return dict.fromkeys(SCREENS, b"current")

    monkeypatch.setattr(generate_screenshots, "capture", capture)
    monkeypatch.setattr(sys, "argv", ["generate_screenshots", "--check", "--output", str(tmp_path)])

    result = generate_screenshots.main()

    assert result == 1
    errors = capsys.readouterr().err
    assert "Regenerate" in errors
    for name in SCREENS:
        assert f"{name}.svg" in errors
    assert "orphan.svg" in errors
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {
        "logs.svg": "old",
        "orphan.svg": "not rendered",
    }
