import hashlib
import json
import runpy
import struct
import time
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.request import Request

import check_comfyui as comfy
import pytest
from doctor import check_configuration, check_prepared
from launcher import discover_recipes, prepare_start, resolve_launch_options, start_command

ROOT = Path(__file__).resolve().parents[1]


def test_serve_persists_error_when_runtime_lock_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    serve = runpy.run_path(str(ROOT / "runtimes/comfyui/scripts/serve.py"))
    log = tmp_path / "server.log"
    missing_lock = tmp_path / "missing.json"

    result = serve["main"](
        ["--runtime-lock", str(missing_lock), "--port", "8188", "--models", str(tmp_path)],
        log=log,
    )

    assert result == 1
    assert "ComfyUI startup failed" in log.read_text()
    assert str(missing_lock) in log.read_text()
    assert str(missing_lock) in capsys.readouterr().err


def test_start_uses_loopback_and_persistent_mounts_without_checkpoint(tmp_path: Path) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]
    data = tmp_path / "data"
    options = resolve_launch_options(
        recipe, name="comfyui", models=data, logs=data / "logs", port=8288
    )

    command = start_command(recipe, options, groups=[123], uid=1000, gid=1000)

    assert not data.exists()
    assert "127.0.0.1:8288:8188" in command
    assert "--device=/dev/kfd" in command
    assert command[-4:] == ["--port", "8188", "--models", "/models/recipes/comfyui/models"]
    root = data / recipe.data_subpath
    for name in ("input", "output", "user"):
        assert f"type=bind,src={root / name},dst=/comfy-data/{name}" in command
    assert f"type=bind,src={data},dst=/models,readonly" in command

    prepare_start(recipe, options)

    assert list((root / "models").iterdir()) == []
    assert all((root / name).is_dir() for name in ("input", "output", "user"))


@pytest.mark.parametrize(
    ("context", "draft", "vision"), [(1024, None, None), (None, "off", None), (None, None, "off")]
)
def test_resolve_launch_options_rejects_llm_flags_for_comfyui(
    tmp_path: Path, context: int | None, draft: str | None, vision: str | None
) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]
    with pytest.raises(ValueError, match="unsupported"):
        resolve_launch_options(
            recipe,
            name="comfyui",
            models=tmp_path,
            logs=tmp_path,
            context=context,
            draft=draft,
            vision=vision,
        )


def test_doctor_warns_without_mutation_when_checkpoint_is_absent(tmp_path: Path) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]

    configuration = check_configuration(recipe)
    prepared = check_prepared(recipe, tmp_path)

    assert configuration.status == "PASS"
    assert prepared.status == "WARN"
    assert "checkpoint" in prepared.detail.lower()
    assert list(tmp_path.iterdir()) == []


def test_workflow_samples_then_decodes_before_saving() -> None:
    graph = json.loads((ROOT / "runtimes/comfyui/workflows/smoke.json").read_text())

    assert graph["7"]["class_type"] == "KSampler"
    assert graph["8"] == {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["7", 0], "vae": ["1", 2]},
    }
    assert graph["9"]["class_type"] == "SaveImage"
    assert graph["9"]["inputs"]["images"] == ["8", 0]


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload))
    )


def test_verify_png_rejects_unknown_critical_chunk(tmp_path: Path) -> None:
    image = tmp_path / "unreadable.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 2, 0, 0, 0))
        + _png_chunk(b"Xtra", b"")
        + _png_chunk(b"IDAT", zlib.compress(b"\x00" * ((512 * 3 + 1) * 512)))
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(ValueError, match="critical PNG chunk"):
        comfy.verify_png(image, 512, 512)


def test_run_workflow_reports_verified_host_image_from_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    graph = json.loads((ROOT / "runtimes/comfyui/workflows/smoke.json").read_text())
    result = tmp_path / "smoke/check_00001_.png"
    result.parent.mkdir()
    result.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00" * ((512 * 3 + 1) * 512)))
        + _png_chunk(b"IEND", b"")
    )
    calls: list[tuple[str, str]] = []

    def respond(request: Request, *, timeout: float) -> BytesIO:
        assert timeout > 0
        calls.append((request.get_method(), request.selector))
        body: dict[str, Any]
        if request.get_method() == "POST":
            assert isinstance(request.data, bytes)
            assert json.loads(request.data)["prompt"] == graph
            body = {"prompt_id": "job-123"}
        else:
            body = {
                "job-123": {
                    "outputs": {
                        "9": {
                            "images": [
                                {"type": "output", "subfolder": "smoke", "filename": result.name}
                            ]
                        }
                    },
                    "status": {"completed": True, "status_str": "success", "messages": []},
                }
            }
        return BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(comfy, "urlopen", respond)
    saved = comfy.run_workflow("http://127.0.0.1:8188", graph, tmp_path, 5, "cold")

    assert saved == result
    assert calls == [("POST", "/prompt"), ("GET", "/history/job-123")]
    assert f"seed 42101, 512x512, job job-123: {result}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("event", "details", "message"),
    [
        (
            "execution_error",
            {"node_id": "8", "node_type": "VAEDecode", "exception_message": "out of memory"},
            "node 8.*VAEDecode.*out of memory",
        ),
        ("execution_cached", {"nodes": ["7"]}, "sampling or decode was cached"),
    ],
)
def test_wait_for_history_reports_job_problem_instead_of_accepting_output(
    monkeypatch: pytest.MonkeyPatch, event: str, details: dict[str, Any], message: str
) -> None:
    history = {
        "job": {
            "status": {"completed": True, "status_str": "success", "messages": [[event, details]]}
        }
    }
    monkeypatch.setattr(comfy, "urlopen", lambda *a, **kw: BytesIO(json.dumps(history).encode()))

    with pytest.raises(ValueError, match=message):
        comfy.wait_for_history("http://127.0.0.1:8188", "job", time.monotonic() + 5)


def test_wait_for_history_times_out_when_job_stays_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 0.75, 1.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(comfy, "urlopen", lambda *a, **kw: BytesIO(b"{}"))

    with pytest.raises(TimeoutError, match="/history/job"):
        comfy.wait_for_history("http://127.0.0.1:8188", "job", 1.0)


@pytest.mark.parametrize("download", [b"checkpoint", b"wrongcheck"])
def test_prepare_checkpoint_publishes_only_verified_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, download: bytes
) -> None:
    payload = b"checkpoint"
    checkpoint = comfy.Checkpoint(
        "test/repo",
        "a" * 40,
        "fixture.safetensors",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
    )
    target = checkpoint.path(tmp_path)
    monkeypatch.setattr(comfy, "urlopen", lambda *a, **kw: BytesIO(download))

    if download == payload:
        comfy.prepare_checkpoint(checkpoint, target)
        assert target.read_bytes() == payload
    else:
        with pytest.raises(ValueError, match="checksum"):
            comfy.prepare_checkpoint(checkpoint, target)
        assert list(target.parent.iterdir()) == []
