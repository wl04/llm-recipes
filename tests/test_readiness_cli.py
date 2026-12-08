"""CLI readiness and start preflight share a non-mutating inspection policy."""

import json
from pathlib import Path
from unittest.mock import patch

import doctor
import launch
import pytest
import readiness
from launcher import discover_recipes

ROOT = Path(__file__).resolve().parents[1]
RECIPES = discover_recipes(ROOT / "recipes")
RECIPE = next(recipe for recipe in RECIPES.values() if "ista" in recipe.name)


@pytest.fixture
def available_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    host = readiness.HostChecks(
        doctor.Finding("Docker", "PASS", "available"),
        doctor.Finding("AMD devices", "PASS", "available"),
        "2026-01-01T00:00:00+00:00",
    )
    monkeypatch.setattr(readiness, "inspect_host", lambda: host)
    monkeypatch.setattr(
        doctor, "inspect_command", lambda *args: doctor.Finding("Image", "PASS", "sha256:abc")
    )
    monkeypatch.setattr(
        doctor, "check_prepared", lambda *args: doctor.Finding("Prepared models", "PASS", "valid")
    )


def test_readiness_returns_effective_requirements_when_json_is_requested(
    tmp_path: Path, available_checks: None, capsys: pytest.CaptureFixture[str]
) -> None:
    models = tmp_path / "absent"

    status = launch.main(
        [
            "readiness",
            RECIPE.name,
            "--models",
            str(models),
            "--draft",
            "off",
            "--vision",
            "off",
            "--json",
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert status == 0
    assert report["schema_version"] == 1
    assert report["state"] == "ready"
    assert report["draft"] == "off"
    assert report["vision"] == "off"
    assert report["models"] == str(models)
    assert report["findings"]
    assert not models.exists()


def test_start_refuses_before_runtime_mutation_when_preparation_is_missing(
    tmp_path: Path, available_checks: None, capsys: pytest.CaptureFixture[str]
) -> None:
    models = tmp_path / "absent"
    with (
        patch(
            "doctor.check_prepared",
            return_value=doctor.Finding(
                "Prepared models", "FAIL", "Missing target", code="missing"
            ),
        ),
        patch("launch.refresh_sudo_ticket"),
        patch("launch.prepare_start") as prepare,
        patch("launch.run_command") as run,
        patch("launch.gpu_groups") as groups,
        patch("launch.start_with_facts", return_value=(0, None)) as start,
    ):
        status = launch.main(["start", RECIPE.name, "--models", str(models)])

    assert status == 1
    assert "needs-preparation" in capsys.readouterr().err
    prepare.assert_not_called()
    run.assert_not_called()
    groups.assert_not_called()
    start.assert_not_called()
    assert not models.exists()


def test_start_skips_readiness_when_dry_run_is_requested(tmp_path: Path) -> None:
    models = tmp_path / "absent"
    with (
        patch("readiness.inspect_recipe") as inspect,
        patch("launch.refresh_sudo_ticket") as authenticate,
    ):
        status = launch.main(["start", RECIPE.name, "--models", str(models), "--dry-run"])

    assert status == 0
    inspect.assert_not_called()
    authenticate.assert_not_called()
    assert not models.exists()


@pytest.mark.parametrize("recipe_name", [RECIPE.name, "comfyui"])
def test_start_preserves_absent_root_when_image_inspection_is_unavailable(
    tmp_path: Path, available_checks: None, recipe_name: str
) -> None:
    models = tmp_path / "absent"
    with (
        patch(
            "doctor.inspect_command",
            return_value=doctor.Finding("Image", "FAIL", "access denied", code="unavailable"),
        ),
        patch("launch.refresh_sudo_ticket"),
        patch("launch.start_with_facts") as start,
    ):
        status = launch.main(["start", recipe_name, "--models", str(models)])

    assert status == 1
    start.assert_not_called()
    assert not models.exists()


def test_doctor_preserves_json_contract_when_findings_have_reason_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch(
        "launch.diagnose", return_value=[doctor.Finding("Image", "FAIL", "missing", code="missing")]
    ):
        status = launch.main(["doctor", RECIPE.name, "--models", str(tmp_path), "--json"])

    assert status == 1
    assert json.loads(capsys.readouterr().out) == [
        {"status": "FAIL", "name": "Image", "detail": "missing"}
    ]
