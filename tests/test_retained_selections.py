import json
import shutil
from pathlib import Path

import pytest
from retained_selections import capture_retained_selections
from runtime_selection_fixtures import selection_record


def _selection(checkout: Path, runtime: str = "comfyui") -> Path:
    config = checkout / "recipes/retained/config"
    config.mkdir(parents=True)
    (config / "launch.json").write_text(json.dumps({"runtime": runtime, "port": 8188}))
    (config / "models.lock.json").write_text("{}")
    release = checkout / "runtimes" / runtime
    (release / "container").mkdir(parents=True)
    (release / "runtime.json").write_text(
        '{"adapter":"comfyui", "engine":"comfyui", "image":"recipes/comfyui:test"}'
    )
    scripts = checkout / "runtimes/comfyui/scripts"
    scripts.mkdir(parents=True)
    (scripts / "serve.py").touch()
    (release / "container/versions.lock.json").write_text("{}")
    return config.parent


def _adopt(prefix: Path, *checkouts: Path) -> Path:
    registry = prefix / "selections"
    registry.mkdir(parents=True, exist_ok=True)
    stack = registry / "retained.json"
    saved = selection_record(prefix, "retained", prefix / "models", *checkouts)
    stack.write_text(json.dumps(saved.record()))
    return stack


def test_capture_retained_selections_keeps_installed_base_and_rollback_choices(
    tmp_path: Path,
) -> None:
    checkout, prefix = tmp_path / "checkout", tmp_path / "prefix"
    older, newer = tmp_path / "older", tmp_path / "newer"
    expected = (
        _selection(checkout),
        _selection(prefix / "app"),
        _selection(prefix / "app.prev"),
    )
    _selection(older, "comfyui/releases/v1")
    _selection(newer, "comfyui/releases/v2")
    stack = _adopt(prefix, older, newer)

    selection = capture_retained_selections(prefix, checkout, "retained")

    assert selection.directories == expected
    assert [recipe.runtime for recipe in selection.selected] == [
        "comfyui",
        "comfyui/releases/v1",
        "comfyui/releases/v2",
    ]
    assert {recipe.directory for recipe in selection.selected} == {prefix / "app/recipes/retained"}
    assert str(stack) in {pin.path for pin in selection.inputs}
    assert all(
        str(directory / "config/models.lock.json") in {pin.path for pin in selection.inputs}
        for directory in expected
    )


@pytest.mark.parametrize("change", ["stack", "new workflow", "build lock"])
def test_capture_retained_selections_detects_changes_to_the_pinned_inputs(
    tmp_path: Path, change: str
) -> None:
    checkout, prefix = tmp_path / "checkout", tmp_path / "prefix"
    base = _selection(checkout)
    _selection(prefix / "app")
    older, newer = tmp_path / "older", tmp_path / "newer"
    _selection(older, "comfyui/releases/v1")
    _selection(newer, "comfyui/releases/v2")
    _adopt(prefix, older, newer)
    original = capture_retained_selections(prefix, checkout, "retained")

    if change == "stack":
        _adopt(prefix, newer, older)
    elif change == "new workflow":
        workflows = base / "config/workflows"
        workflows.mkdir()
        (workflows / "other.lock.json").write_text("[]")
    else:
        path = newer / "runtimes/comfyui/releases/v2/container/versions.lock.json"
        path.write_text('{"changed": true}')
        with pytest.raises(ValueError, match="verified runtime inputs changed"):
            capture_retained_selections(prefix, checkout, "retained")
        return
    current = capture_retained_selections(prefix, checkout, "retained")

    assert current != original


def test_capture_retained_selections_refuses_missing_adopted_choice_despite_installed_base(
    tmp_path: Path,
) -> None:
    checkout, prefix = tmp_path / "checkout", tmp_path / "prefix"
    _selection(checkout)
    _selection(prefix / "app")
    newer = tmp_path / "newer"
    _selection(newer, "comfyui/releases/v2")
    older = tmp_path / "older"
    _selection(older, "comfyui/releases/v1")
    _adopt(prefix, older, newer)
    shutil.rmtree(older)

    with pytest.raises((OSError, ValueError), match="older"):
        capture_retained_selections(prefix, checkout, "retained")


@pytest.mark.parametrize("redirect", ["registry", "prefix ancestor", "runtime", "workflow"])
def test_capture_retained_selections_refuses_redirected_authority(
    tmp_path: Path, redirect: str
) -> None:
    checkout, prefix = tmp_path / "checkout", tmp_path / "prefix"
    recipe = _selection(checkout)
    prefix.mkdir()
    if redirect == "registry":
        (prefix / "selections").symlink_to("missing/../selections", target_is_directory=True)
    elif redirect == "prefix ancestor":
        alias = tmp_path / "alias"
        alias.symlink_to("missing/../alias", target_is_directory=True)
        prefix = alias / "runtime"
    elif redirect == "runtime":
        root = checkout / "runtimes/comfyui"
        moved = checkout / "external"
        root.rename(moved)
        root.symlink_to(moved, target_is_directory=True)
    else:
        (recipe / "config/workflows").symlink_to("missing/../workflows", target_is_directory=True)

    with pytest.raises(ValueError, match="Redirected retained selection"):
        capture_retained_selections(prefix, checkout, "retained")
