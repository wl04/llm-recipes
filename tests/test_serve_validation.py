"""Tests for prepared-model metadata validation in serve.py."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import exl3_artifacts
import pytest
from exl3_artifacts import inspect_source, receipt_path, record_source_preparation
from exl3_fixtures import locked_source, restore_source, write_conversion
from ruamel.yaml import YAML

RECIPE_SCRIPTS = Path(__file__).resolve().parents[1] / "runtimes" / "exllamav3-tabbyapi" / "scripts"
sys.path.insert(0, str(RECIPE_SCRIPTS))

import serve  # noqa: E402


@pytest.fixture
def tabby_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    recipe = tmp_path / "recipe"
    config = recipe / "config"
    config.mkdir(parents=True)
    data = tmp_path / "data"
    model = restore_source(data, "target")
    spec = locked_source("target")
    prepared = data / "recipes/recipe/prepared/base"
    identities, _ = inspect_source(model, spec, verify=True)
    record_source_preparation(prepared, spec, identities)
    (config / "launch.json").write_text('{"runtime":"exllamav3-tabbyapi"}')
    (config / "models.lock.json").write_text(json.dumps({"target": spec}))
    (config / "tabby.yml").write_text(
        json.dumps({"model": {"model_name": "target"}, "draft_model": {}})
    )
    runtime = tmp_path / "runtime"
    (runtime / "container").mkdir(parents=True)
    image = '{"version":"locked"}'
    (runtime / "container/versions.lock.json").write_text(image)
    image_lock = tmp_path / "image.lock.json"
    image_lock.write_text(image)
    monkeypatch.setattr(
        serve,
        "Path",
        lambda path: {"/opt/build/versions.lock.json": image_lock, "/models": data}.get(
            path, Path(path)
        ),
    )
    monkeypatch.setattr(serve, "RUNTIME", runtime)
    # The upstream TabbyAPI schema is only installed in the image.
    monkeypatch.setattr(serve, "validate_sections", lambda _config: None)
    monkeypatch.setattr(
        sys, "argv", ["serve.py", "--recipe", str(recipe), "--draft", "off", "--context", "8192"]
    )
    return image_lock, receipt_path(prepared, spec)


def test_main_passes_validated_settings_to_tabby_when_preparation_matches(
    tabby_startup: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "previous")
    monkeypatch.setattr(
        subprocess, "check_output", lambda *args, **kwargs: '{"index":1,"gpu":"R9700"}'
    )
    monkeypatch.setattr(serve, "prepare_runtime", lambda _source: instance)
    execv = Mock()
    monkeypatch.setattr(os, "execv", execv)

    serve.main()

    config_path = instance / "config.yml"
    execv.assert_called_once_with(
        sys.executable, [sys.executable, "/opt/src/tabbyAPI/main.py", "--config", str(config_path)]
    )
    config = YAML(typ="safe").load(config_path)
    assert config["model"]["max_seq_len"] == config["model"]["cache_size"] == 8192
    assert config["draft_model"]["draft_mode"] == "disabled"
    assert config["model"]["model_name"] == "target"
    assert config["model"]["model_dir"] == str(tmp_path / "data/models")
    assert os.environ["HIP_VISIBLE_DEVICES"] == "1"


@pytest.mark.parametrize(
    ("mismatch", "message"),
    [
        ("image", "Image pins differ"),
        ("receipt", "Stale EXL3 source verification"),
        ("changed", "Stale EXL3 source verification"),
    ],
)
def test_main_refuses_tabby_startup_when_preparation_is_stale(
    tabby_startup: tuple[Path, Path],
    mismatch: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_lock, receipt = tabby_startup
    if mismatch == "changed":
        (tmp_path / "data/models/target/config.json").write_bytes(b"!!")
    else:
        (image_lock if mismatch == "image" else receipt).write_text('{"source":{},"sha256":{}}')
    probe = Mock(side_effect=AssertionError("Unexpected GPU probe"))
    execv = Mock(side_effect=AssertionError("Unexpected engine launch"))
    monkeypatch.setattr(subprocess, "check_output", probe)
    monkeypatch.setattr(os, "execv", execv)

    with pytest.raises((RuntimeError, ValueError), match=message):
        serve.main()

    probe.assert_not_called()
    execv.assert_not_called()


@pytest.mark.parametrize("contents", [None, "{ not json"], ids=["missing", "malformed"])
def test_main_rejects_recipe_when_launch_settings_are_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    contents: str | None,
) -> None:
    if contents is not None:
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "launch.json").write_text(contents)
    monkeypatch.setattr(sys, "argv", ["serve", "--recipe", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_call:
        serve.main()

    captured = capsys.readouterr()

    assert exit_call.value.code == 2
    assert "config/launch.json" in captured.err
    assert "launch settings are not readable" in captured.err


def test_main_rejects_recipe_when_launch_settings_have_no_runtime_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "launch.json").write_text('{"runtime": 7}')
    monkeypatch.setattr(sys, "argv", ["serve", "--recipe", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_call:
        serve.main()

    captured = capsys.readouterr()

    assert exit_call.value.code == 2
    assert 'launch settings have no "runtime" field' in captured.err


def test_main_rejects_recipe_for_another_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "launch.json").write_text('{"runtime": "exllamav2"}')
    monkeypatch.setattr(sys, "argv", ["serve", "--recipe", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_call:
        serve.main()

    captured = capsys.readouterr()

    assert exit_call.value.code == 2
    assert "expected an exllamav3-tabbyapi recipe" in captured.err


def test_main_selects_draft_and_build_from_recipe_release(
    tabby_startup: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_lock, _ = tabby_startup
    config = tmp_path / "recipe/config"
    key = "v1.6.6-rocm10.2"
    spec = locked_source("target")
    (config / "launch.json").write_text(
        json.dumps({"runtime": f"exllamav3-tabbyapi/releases/{key}"})
    )
    models = {
        "target": spec,
        "draft": locked_source("original"),
        "conversion": {"arguments": ["-b", "3"], "directory": "draft"},
    }
    (config / "models.lock.json").write_text(json.dumps(models))
    native = json.loads((config / "tabby.yml").read_text())
    native["draft_model"] = {
        "draft_model_name": "draft",
    }
    (config / "tabby.yml").write_text(json.dumps(native))
    pins = tmp_path / "runtime/releases" / key / "container"
    pins.mkdir(parents=True)
    image_lock.write_text('{"version":"candidate"}')
    (pins / "versions.lock.json").write_text(image_lock.read_text())
    draft = tmp_path / "data/recipes/recipe/prepared" / key / "draft"
    write_conversion(draft, models, {"version": "candidate"})
    instance = tmp_path / "server"
    instance.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_kw: '{"index":0,"gpu":"GPU"}')
    monkeypatch.setattr(serve, "prepare_runtime", lambda _source: instance)
    monkeypatch.setattr(os, "execv", Mock())
    monkeypatch.setattr(sys, "argv", ["serve", "--recipe", str(config.parent)])

    serve.main()

    served = YAML(typ="safe").load(instance / "config.yml")
    assert served["model"]["model_dir"] == str(tmp_path / "data/models")
    assert served["draft_model"]["draft_model_dir"] == str(draft.parent)


def test_check_conversion_refuses_same_size_edited_draft_without_rehash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from exl3_artifacts import check_conversion
    from exl3_fixtures import ARTIFACT, PAYLOAD

    lock = {
        "target": locked_source("target"),
        "draft": locked_source("source"),
        "conversion": {"directory": "converted", "arguments": ["-b", "3"]},
    }
    build = {"engine": "fixture"}
    output = tmp_path / "converted"
    write_conversion(output, lock, build)
    file = output / ARTIFACT
    info = file.stat()
    file.write_bytes(b"!" * len(PAYLOAD))
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    monkeypatch.setattr(
        "model_artifacts.sha256", lambda *_: pytest.fail("Start rehashed the draft")
    )

    with pytest.raises(ValueError, match=r"draft.*changed"):
        check_conversion(tmp_path, lock, build)


def test_main_uses_explicit_runtime_pin_for_image_lock_and_draft_path(
    tabby_startup: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image, _ = tabby_startup
    pin = tmp_path / "runtime/releases/v99.0.0/container/versions.lock.json"
    pin.parent.mkdir(parents=True)
    candidate_lock = {"version": "candidate"}
    pin.write_text(json.dumps(candidate_lock))
    image.write_text(json.dumps(candidate_lock))
    config_root = tmp_path / "recipe/config"
    config = config_root / "tabby.yml"
    native = json.loads(config.read_text())
    native["draft_model"] = {"draft_model_name": "draft"}
    config.write_text(json.dumps(native))
    models = config_root / "models.lock.json"
    lock = json.loads(models.read_text())
    lock["conversion"] = {"directory": "draft"}
    models.write_text(json.dumps(lock))
    prepared = tmp_path / "data/recipes/recipe/prepared/v99.0.0"
    monkeypatch.setattr(
        sys,
        "argv",
        [*sys.argv, "--draft", "on", "--runtime-pin", "exllamav3-tabbyapi/releases/v99.0.0"],
    )

    def observe_conversion(directory: Path, _lock: object, versions: object) -> None:
        assert directory == prepared
        assert versions == candidate_lock

    conversion = Mock(side_effect=observe_conversion)
    monkeypatch.setattr(exl3_artifacts, "check_conversion", conversion)
    monkeypatch.setattr(subprocess, "check_output", Mock(side_effect=RuntimeError("Stop at GPU")))

    with pytest.raises(RuntimeError, match="Stop at GPU"):
        serve.main()

    conversion.assert_called_once()
    observed = YAML(typ="safe").load(capsys.readouterr().out)
    assert observed["draft_model"]["draft_model_dir"] == str(prepared)
