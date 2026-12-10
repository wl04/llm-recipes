"""Read-only prerequisite checks and launch gating without workstation dependencies."""

import errno
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import doctor
import pytest
import readiness
from launcher import Recipe, discover_recipes, resolve_launch_options

ROOT = Path(__file__).resolve().parents[1]
RECIPES = discover_recipes(ROOT / "recipes")
STRATA = next(recipe for recipe in RECIPES.values() if "ista" in recipe.name)
COMFYUI = RECIPES["comfyui"]


def available_host() -> readiness.HostChecks:
    return readiness.HostChecks(
        doctor.Finding("Docker", "PASS", "available"),
        doctor.Finding("AMD devices", "PASS", "available"),
        "2026-01-01T00:00:00+00:00",
    )


@pytest.mark.parametrize(
    ("returncode", "stderr", "state"),
    [
        (0, "", "ready"),
        (1, "Error response from daemon: No such image: example:tag", "needs-preparation"),
        (1, "sudo: a password is required", "unknown"),
        (1, "Cannot connect to the Docker daemon", "unknown"),
    ],
)
def test_inspect_recipe_distinguishes_missing_image_from_failure(
    tmp_path: Path, returncode: int, stderr: str, state: str
) -> None:
    with (
        patch(
            "doctor.subprocess.run",
            return_value=subprocess.CompletedProcess([], returncode, "sha256:abc", stderr),
        ),
        patch(
            "doctor.check_prepared", return_value=doctor.Finding("Prepared models", "PASS", "valid")
        ),
    ):
        report = readiness.inspect_recipe(STRATA, tmp_path, host=available_host())

    assert report.state == state
    assert report.ready is (state == "ready")
    assert not list(tmp_path.iterdir())


def test_inspect_recipe_retains_unknown_image_when_docker_is_unavailable(tmp_path: Path) -> None:
    host = replace(
        available_host(), docker=doctor.Finding("Docker", "FAIL", "authentication failed")
    )
    with patch("doctor.subprocess.run") as run:
        report = readiness.inspect_recipe(STRATA, tmp_path / "absent", host=host)

    assert report.state == "unknown"
    assert next(item for item in report.findings if item.id == "image").status == "unknown"
    assert (
        next(item for item in report.findings if item.id == "models").status == "needs-preparation"
    )
    run.assert_not_called()
    assert not (tmp_path / "absent").exists()


def test_inspect_recipe_applies_effective_capabilities_without_changing_recipe(
    tmp_path: Path,
) -> None:
    with (
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")),
        patch(
            "doctor.check_prepared", return_value=doctor.Finding("Prepared models", "PASS", "valid")
        ) as prepared,
        patch(
            "doctor.check_configuration",
            return_value=doctor.Finding("Configuration", "PASS", "valid"),
        ) as configuration,
    ):
        report = readiness.inspect_recipe(
            STRATA, tmp_path, draft="off", vision="off", host=available_host()
        )

    effective = prepared.call_args.args[0]
    assert effective.draft == "off"
    assert effective.vision == "off"
    assert configuration.call_args.args[0] == effective
    assert STRATA.draft == "on"
    assert STRATA.vision == "cpu"
    assert report.draft == "off"
    assert report.vision == "off"
    assert report.ready


@pytest.mark.parametrize("status", ["WARN", "FAIL"])
def test_inspect_recipe_allows_service_start_when_optional_workflow_fails(
    tmp_path: Path, status: str
) -> None:
    with (
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")),
        patch(
            "doctor.check_prepared",
            return_value=doctor.Finding(
                "Prepared models", status, "optional checkpoint unavailable"
            ),
        ),
        patch(
            "doctor.check_configuration",
            return_value=doctor.Finding("Configuration", status, "optional workflow invalid"),
        ),
    ):
        report = readiness.inspect_recipe(COMFYUI, tmp_path, host=available_host())

    assert report.ready
    assert len([item for item in report.findings if item.status == "warning"]) >= 2
    assert all(
        not item.required for item in report.findings if item.id in {"models", "configuration"}
    )


def test_inspect_recipe_reports_unknown_when_model_metadata_cannot_be_read(tmp_path: Path) -> None:
    with (
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")),
        patch(
            "doctor.check_prepared",
            return_value=doctor.Finding(
                "Prepared models", "FAIL", "permission denied", code="unavailable"
            ),
        ),
    ):
        report = readiness.inspect_recipe(STRATA, tmp_path, host=available_host())

    assert report.state == "unknown"
    models = next(item for item in report.findings if item.id == "models")
    assert models.actions == ("check-access", "refresh")


def test_inspect_recipe_reports_unknown_when_image_identity_is_empty(tmp_path: Path) -> None:
    with (
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "")),
        patch(
            "doctor.check_prepared", return_value=doctor.Finding("Prepared models", "PASS", "valid")
        ),
    ):
        report = readiness.inspect_recipe(STRATA, tmp_path, host=available_host())

    assert report.state == "unknown"
    assert not report.ready


def test_inspect_recipe_blocks_when_runtime_entrypoint_is_missing(tmp_path: Path) -> None:
    recipe = replace(COMFYUI, runtime_directory=tmp_path / "runtime")
    with patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")):
        report = readiness.inspect_recipe(recipe, tmp_path, host=available_host())

    assert report.state == "blocked"
    assert next(item for item in report.findings if item.id == "runtime").status == "blocked"
    assert not (tmp_path / "runtime").exists()


def test_require_ready_rejects_start_without_creating_directories(tmp_path: Path) -> None:
    models = tmp_path / "absent"
    options = resolve_launch_options(STRATA, name=STRATA.name, models=models, logs=models / "logs")
    with (
        patch("readiness.inspect_host", return_value=available_host()),
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")),
        pytest.raises(readiness.NotReadyError, match="needs-preparation") as caught,
    ):
        readiness.require_ready(STRATA, options)

    assert caught.value.report.recipe == STRATA.name
    assert "prepare" in str(caught.value).lower()
    assert not models.exists()


@pytest.mark.parametrize("draft", ["off", "on"])
def test_check_configuration_ignores_unused_mtp_path_when_drafting_is_off(
    tmp_path: Path, draft: str
) -> None:
    import shutil

    shutil.copytree(STRATA.directory / "config", tmp_path / "config")
    native_path = tmp_path / "config/strata.json"
    native = json.loads(native_path.read_text())
    native["args"][native["args"].index("--mtp") + 1] = "/obsolete/draft"
    native_path.write_text(json.dumps(native))
    recipe = replace(STRATA, directory=tmp_path, draft=draft)

    finding = doctor.check_configuration(recipe)

    assert finding.status == ("PASS" if draft == "off" else "FAIL")


@pytest.mark.parametrize("failure", ["missing", "permission"])
def test_inspect_recipe_classifies_configuration_failure_when_native_file_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import shutil

    shutil.copytree(STRATA.directory / "config", tmp_path / "config")
    native = tmp_path / "config/strata.json"
    if failure == "missing":
        native.unlink()
    original_read = Path.read_text

    def read(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        if path == native and failure == "permission":
            raise PermissionError("native configuration access denied")
        return original_read(path, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(Path, "read_text", read)
    with (
        patch("doctor.inspect_command", return_value=doctor.Finding("Image", "PASS", "image-id")),
        patch(
            "doctor.check_prepared", return_value=doctor.Finding("Prepared models", "PASS", "valid")
        ),
    ):
        report = readiness.inspect_recipe(
            replace(STRATA, directory=tmp_path), tmp_path, host=available_host()
        )

    assert report.state == ("blocked" if failure == "missing" else "unknown")


def prepared_strata(tmp_path: Path) -> tuple[Recipe, Path]:
    folder = tmp_path / "recipe"
    (folder / "config").mkdir(parents=True)
    lock = {
        "model_id": "test-model",
        "files": [
            {"path": "target.gguf", "size_bytes": 3},
            {"path": "projector-bf16.gguf", "size_bytes": 7},
        ],
        "projector": {
            "source": "projector-bf16.gguf",
            "path": "projectors/q8.gguf",
            "size_bytes": 5,
        },
    }
    (folder / "config/models.lock.json").write_text(json.dumps(lock))
    recipe = replace(STRATA, directory=folder, draft="off", vision="off")
    root = tmp_path / "models" / recipe.data_subpath
    shard = tmp_path / "models/models/test-model/target.gguf"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"abc")
    prepared = root / "prepared" / recipe.runtime_directory.name
    prepared.mkdir(parents=True)
    versions = json.loads((recipe.runtime_directory / "container/versions.lock.json").read_text())
    (prepared / "prepared.json").write_text(
        json.dumps(
            {
                "models": {key: value for key, value in lock.items() if key != "projector"},
                "image": versions,
            }
        )
    )
    for name in doctor.STRATA_PACK_FILES:
        path = prepared / "packs/iq3_xxs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("artifact")

    return recipe, prepared


def test_check_prepared_ignores_projector_when_effective_vision_is_off(tmp_path: Path) -> None:
    recipe, _ = prepared_strata(tmp_path)
    assert doctor.check_prepared(recipe, tmp_path / "models").status == "PASS"
    assert (
        doctor.check_prepared(replace(recipe, vision="cpu"), tmp_path / "models").status == "FAIL"
    )


@pytest.mark.parametrize("boundary", ["payload", "receipt"])
def test_check_prepared_preserves_observation_failure_when_artifact_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    recipe, prepared = prepared_strata(tmp_path)
    if boundary == "receipt":
        receipt_path = prepared / "prepared.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["artifact_schema"] = 1
        receipt_path.write_text(json.dumps(receipt))
    blocked = prepared / ("artifacts.json" if boundary == "receipt" else "packs/iq3_xxs/dense.bin")
    original_stat = Path.stat
    original_read = Path.read_text

    def stat_file(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == blocked:
            raise PermissionError(errno.EACCES, "artifact access denied", str(path))
        return original_stat(path, follow_symlinks=follow_symlinks)

    def read_file(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        if path == blocked:
            raise PermissionError(errno.EACCES, "artifact access denied", str(path))
        return original_read(path, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(Path, "stat", stat_file)
    monkeypatch.setattr(Path, "read_text", read_file)

    finding = doctor.check_prepared(recipe, tmp_path / "models")

    assert finding.status == "FAIL"
    assert finding.code == "unavailable"
    assert "artifact access denied" in finding.detail
