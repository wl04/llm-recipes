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
def test_prepare_resumes_missing_asset_when_another_asset_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supports_ranges: bool
) -> None:
    payload = b"test model bytes"
    directory = tmp_path / "locks"
    directory.mkdir()
    pin = {
        "model_id": "test-source",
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
    models = data / "models/test-source"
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
    pin = prepare.Checkpoint(
        "test/repo",
        "a" * 40,
        "checkpoints/model.safetensors",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
        model_id="test-source",
    )
    target = root / "models/test-source/checkpoints/model.safetensors"
    monkeypatch.setattr(prepare, "urlopen", lambda *_args, **_kwargs: Response(payload, 200))
    previous = os.umask(0o002)
    try:
        prepare.prepare_checkpoint(pin, root)
    finally:
        os.umask(previous)

    assert target.read_bytes() == payload
    directories = (root, root / "models", target.parent.parent, target.parent)
    assert all(directory.stat().st_mode & 0o022 == 0 for directory in directories)


@pytest.mark.parametrize(("workflow", "count"), [("hunyuan3d-2.1", 1), ("trellis2", 7)])
def test_workflow_locks_resolve_to_distinct_model_files(workflow: str, count: int) -> None:
    pins = prepare.load_workflow(prepare.LOCKS / f"{workflow}.lock.json")
    assert len(pins) == len({pin.path(Path("/models")) for pin in pins}) == count


def test_prepare_downloads_missing_source_without_reusing_recipe_file(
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
        model_id="source-id",
    )
    target = tmp_path / "models/source-id/renamed.safetensors"
    monkeypatch.setattr(prepare, "urlopen", lambda *a, **kw: Response(b"weights", 200))

    prepare.prepare_checkpoint(model, tmp_path)

    assert target.read_bytes() == source.read_bytes() == b"weights"
    assert not target.samefile(source)


@pytest.mark.parametrize("smoke", [False, True])
def test_main_uses_selected_recipe_without_downloading_unselected_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    smoke: bool,
) -> None:
    recipe = tmp_path / "catalog/selected-comfyui"
    payload = b"pinned model"
    pin = {
        "model_id": "test-source",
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
    target = data / "models/test-source/pinned.safetensors"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    before = target.stat().st_mtime_ns
    monkeypatch.setattr(prepare, "urlopen", lambda *a, **kw: pytest.fail("Unexpected download"))
    selection = ["--smoke"] if smoke else ["custom"]

    result = prepare.main(["--recipe", str(recipe), "--models", str(data), *selection])

    assert result == 0
    assert target.read_bytes() == payload
    assert target.stat().st_mtime_ns == before
    assert not (data / "recipes").exists()


@pytest.mark.parametrize("model_id", [None, "../source", "Publisher/source"])
def test_parse_checkpoint_rejects_invalid_source_ids_for_preparation(model_id: str | None) -> None:
    lock = {
        "repository": "publisher/source",
        "revision": "a" * 40,
        "filename": "source.safetensors",
        "size_bytes": 1,
        "sha256": "a" * 64,
    }
    if model_id is not None:
        lock["model_id"] = model_id

    with pytest.raises(ValueError, match="model bundle ID"):
        prepare.parse_checkpoint(lock, Path("models.lock.json"))


@pytest.mark.parametrize("redirected", [False, True])
def test_prepare_refuses_conflicting_source_without_replacing_or_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, redirected: bool
) -> None:
    pin = prepare.Checkpoint(
        "test/repo",
        "a" * 40,
        "file.safetensors",
        3,
        hashlib.sha256(b"new").hexdigest(),
        model_id="source-id",
    )
    target = tmp_path / "models/source-id/file.safetensors"
    target.parent.mkdir(parents=True)
    existing = tmp_path / "existing" if redirected else target
    existing.write_bytes(b"old")
    if redirected:
        target.symlink_to(existing)
    monkeypatch.setattr(prepare, "urlopen", lambda *a, **kw: pytest.fail("Unexpected download"))

    with pytest.raises(ValueError, match="Redirected" if redirected else "checksum"):
        prepare.prepare_checkpoint(pin, tmp_path)

    assert target.read_bytes() == b"old"
    assert target.is_symlink() == redirected


def test_load_workflow_rejects_two_source_bundles_in_the_same_comfyui_slot(tmp_path: Path) -> None:
    lock = tmp_path / "workflow.lock.json"
    pin = {
        "repository": "test/repo",
        "revision": "a" * 40,
        "filename": "vae/file.safetensors",
        "size_bytes": 7,
        "sha256": "a" * 64,
    }
    lock.write_text(json.dumps([{**pin, "model_id": model_id} for model_id in ("first", "second")]))

    with pytest.raises(
        ValueError, match=r"Conflicting ComfyUI model pins for vae/file\.safetensors"
    ):
        prepare.load_workflow(lock)


def test_main_refuses_unapproved_file_lost_after_download_begins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from lifecycle_locks import data_guard

    recipe = tmp_path / "recipe"
    lock = recipe / "config/workflows/workflow.lock.json"
    lock.parent.mkdir(parents=True)
    pin = {
        "model_id": "source",
        "repository": "test/repo",
        "revision": "a" * 40,
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"asset").hexdigest(),
    }
    lock.write_text(
        json.dumps(
            [
                {**pin, "filename": "missing.safetensors"},
                {**pin, "filename": "restored.safetensors"},
            ]
        )
    )
    data_root = tmp_path / "data"
    restored = data_root / "models/source/restored.safetensors"
    restored.parent.mkdir(parents=True)
    restored.write_bytes(b"asset")

    def fetch(request: Request, *, timeout: int) -> Response:
        assert request.full_url.endswith("/missing.safetensors")
        restored.unlink()
        return Response(b"asset", 200)

    monkeypatch.setattr(prepare, "urlopen", fetch)
    with data_guard(data_root, exclusive=True) as guard:
        result = prepare.main(
            [
                "workflow",
                "--recipe",
                str(recipe),
                "--models",
                str(data_root),
                "--data-guard-fd",
                str(guard),
                "--lock-sha256",
                hashlib.sha256(lock.read_bytes()).hexdigest(),
                "--approved-files",
                "models/source/missing.safetensors",
            ]
        )

    assert result == 1
    assert "preview preparation again" in capsys.readouterr().err
    assert restored.with_name("missing.safetensors").read_bytes() == b"asset"
    assert not restored.exists()


@pytest.mark.parametrize("workflow", [False, True])
def test_main_refuses_same_path_with_lock_edited_after_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workflow: bool,
) -> None:
    from lifecycle_locks import data_guard

    recipe = tmp_path / "recipe"
    lock = recipe / ("config/workflows/test.lock.json" if workflow else "config/models.lock.json")
    lock.parent.mkdir(parents=True)
    pin = {
        "model_id": "source",
        "repository": "test/approved",
        "revision": "a" * 40,
        "filename": "file.safetensors",
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"asset").hexdigest(),
    }
    original = json.dumps([pin] if workflow else pin).encode()
    lock.write_bytes(original)
    approved_digest = hashlib.sha256(original).hexdigest()
    changed = {**pin, "repository": "test/replaced", "revision": "b" * 40}
    lock.write_text(json.dumps([changed] if workflow else changed))
    data = tmp_path / "data"
    monkeypatch.setattr(
        prepare, "urlopen", lambda *_a, **_k: pytest.fail("Downloaded unapproved asset")
    )

    with data_guard(data, exclusive=True) as guard:
        result = prepare.main(
            [
                "test" if workflow else "--smoke",
                "--recipe",
                str(recipe),
                "--models",
                str(data),
                "--data-guard-fd",
                str(guard),
                "--lock-sha256",
                approved_digest,
                "--approved-files",
                "models/source/file.safetensors",
            ]
        )

    assert result == 1
    assert "lock changed" in capsys.readouterr().err
    assert not (data / "models").exists()


def test_verify_checkpoint_for_use_reuses_prepared_identity_and_rechecks_modified_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = prepare.Checkpoint(
        "test/repo", "a" * 40, "file.safetensors", 5, hashlib.sha256(b"asset").hexdigest(), "source"
    )
    path = pin.path(tmp_path / "data")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"asset")
    prepare.prepare_checkpoint(pin, tmp_path / "data")
    previous = path.stat()
    with monkeypatch.context() as no_hash:
        no_hash.setattr(hashlib, "file_digest", lambda *_: pytest.fail("Rehashed verified bytes"))

        prepare.verify_checkpoint_for_use(pin, path)

    path.write_bytes(b"wrong")
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    with pytest.raises(ValueError, match="checksum"):
        prepare.verify_checkpoint_for_use(pin, path)
