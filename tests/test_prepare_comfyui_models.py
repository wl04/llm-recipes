import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from urllib.request import Request

import prepare_comfyui_models as prepare
import pytest


class Response(BytesIO):
    def __init__(self, data: bytes, status: int, content_range: str = ""):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Range": content_range}


@pytest.mark.parametrize("supports_ranges", [True, False])
def test_prepare_resumes_an_interrupted_workflow_and_reuses_browser_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supports_ranges: bool
) -> None:
    payload = b"test model bytes"
    directory = tmp_path / "locks"
    directory.mkdir()
    pin = {
        "repository": "test/repo",
        "revision": "a" * 40,
        "filename": "vae/first.safetensors",
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    (directory / "trial.lock.json").write_text(
        json.dumps(
            [
                {**pin, "sha256": hashlib.sha256(payload[::-1]).hexdigest()},
                {**pin, "filename": "clip_vision/second.safetensors"},
            ]
        )
    )
    monkeypatch.setattr(prepare, "LOCKS", directory)
    data = tmp_path / "data"
    monkeypatch.setenv("LLM_RECIPES_HOME", str(data))
    models = data / "recipes/comfyui/models"
    first = models / "vae/first.safetensors"
    first.parent.mkdir(parents=True)
    first.write_bytes(payload[::-1])
    second = models / "clip_vision/second.safetensors"
    requests: list[str | None] = []

    def fetch(request: Request, *, timeout: int) -> Response:
        assert request.full_url.endswith("/clip_vision/second.safetensors")
        requests.append(request.get_header("Range"))
        if len(requests) == 1:
            return Response(payload[:5], 200)
        if supports_ranges:
            return Response(payload[5:], 206, f"bytes 5-{len(payload) - 1}/{len(payload)}")
        return Response(payload, 200)

    monkeypatch.setattr(prepare, "urlopen", fetch)
    assert prepare.main(["trial"]) == 1
    assert not second.exists()
    assert prepare.main(["trial", "--models", str(data)]) == 0
    assert second.read_bytes() == payload
    assert prepare.main(["trial"]) == 0
    assert requests == [None, "bytes=5-"]


def test_prepare_checkpoint_creates_safe_parents_under_shared_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"checkpoint"
    root = tmp_path / "data"
    recipe = root / "recipes/comfyui"
    pin = prepare.Checkpoint(
        "test/repo",
        "a" * 40,
        "checkpoints/model.safetensors",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
    )
    target = pin.path(recipe)
    monkeypatch.setattr(prepare, "urlopen", lambda *_args, **_kwargs: Response(payload, 200))
    previous = os.umask(0o002)
    try:
        prepare.prepare_checkpoint(pin, target, root)
    finally:
        os.umask(previous)

    assert target.read_bytes() == payload
    directories = (recipe.parent, recipe, recipe / "models", target.parent)
    assert all(directory.stat().st_mode & 0o022 == 0 for directory in directories)


@pytest.mark.parametrize(("workflow", "count"), [("hunyuan3d-2.1", 1), ("trellis2", 7)])
def test_workflow_locks_resolve_to_distinct_model_files(workflow: str, count: int) -> None:
    pins = prepare.load_workflow(prepare.LOCKS / f"{workflow}.lock.json")
    assert len(pins) == len({pin.path(Path("/models")) for pin in pins}) == count


def test_workflow_reuses_verified_weights_across_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "recipes/other-runtime/models/another-filename"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"weights")
    model = prepare.Checkpoint(
        "other/publisher",
        "f" * 40,
        "renamed.safetensors",
        7,
        hashlib.sha256(b"weights").hexdigest(),
    )
    target = model.path(tmp_path / "recipes/comfyui")
    monkeypatch.setattr(prepare, "urlopen", lambda *a, **kw: pytest.fail("Unexpected download"))

    prepare.prepare_checkpoint(model, target, tmp_path)

    assert target.samefile(source)


@pytest.mark.parametrize("smoke", [False, True])
def test_main_uses_selected_recipe_without_downloading_unselected_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    smoke: bool,
) -> None:
    recipe = tmp_path / "catalog/selected-comfyui"
    payload = b"pinned model"
    pin = {
        "repository": "test/repo",
        "revision": "a" * 40,
        "filename": "pinned.safetensors",
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    lock = recipe / ("config/models.lock.json" if smoke else "config/workflows/custom.lock.json")
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps(pin if smoke else [pin]))
    data = tmp_path / "data"
    target = data / "recipes/selected-comfyui/models/checkpoints/pinned.safetensors"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    before = target.stat().st_mtime_ns
    monkeypatch.setattr(prepare, "urlopen", lambda *a, **kw: pytest.fail("Unexpected download"))
    selection = ["--smoke"] if smoke else ["custom"]

    result = prepare.main(["--recipe", str(recipe), "--models", str(data), *selection])

    assert result == 0
    assert target.read_bytes() == payload
    assert target.stat().st_mtime_ns == before
    assert not (data / "recipes/comfyui").exists()
