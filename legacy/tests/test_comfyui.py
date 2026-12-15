import hashlib
import json
import os
import runpy
import struct
import subprocess
import time
import zlib
from dataclasses import replace
from http.client import RemoteDisconnected
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.request import Request

import check_comfyui as comfy
import launch
import prepare_comfyui_models as models
import pytest
from doctor import check_configuration, check_prepared
from launcher import (
    Recipe,
    comfyui_data_guard,
    discover_recipes,
    prepare_start,
    resolve_launch_options,
    select_image,
    start_command,
)

ROOT = Path(__file__).resolve().parents[1]


def test_check_service_retries_disconnected_socket_during_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = {"comfyui_version": "0.46.4", "torch_version": "2.15.0+rocm10.2.0"}
    stats = {
        "system": {"comfyui_version": "0.46.4", "pytorch_version": "2.15.0+rocm10.2.0"},
        "devices": [{"name": "cuda:0 Radeon AI PRO R9700", "type": "cuda"}],
    }
    failures = iter([RemoteDisconnected("starting"), ConnectionResetError("starting")])

    def respond(*_args: object, **_kwargs: object) -> BytesIO:
        if error := next(failures, None):
            raise error
        return BytesIO(json.dumps(stats).encode())

    monkeypatch.setattr(comfy, "local_urlopen", respond)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    assert comfy.check_service("http://127.0.0.1:8188", lock, 5.0) == stats


@pytest.mark.parametrize("types", [[], ["cpu"], ["cuda", "cuda"]])
def test_check_service_rejects_unexpected_device_set(
    monkeypatch: pytest.MonkeyPatch, types: list[str]
) -> None:
    stats = {"system": {}, "devices": [{"name": kind, "type": kind} for kind in types]}
    monkeypatch.setattr(comfy, "api_request", lambda *_args: stats)

    with pytest.raises(ValueError, match="one HIP device"):
        comfy.check_service("http://127.0.0.1:8188", {}, 1.0)


def test_start_resolves_comfyui_again_while_holding_data_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = discover_recipes(ROOT / "recipes", local=False)["comfyui"]
    selected = select_image(previous, "comfyui:candidate")
    seen: list[str] = []

    def discover(_root: Path, *, name: str) -> dict[str, Recipe]:
        assert name == "comfyui"
        if not seen:
            seen.append("initial lookup")
            return {"comfyui": previous}
        with (
            pytest.raises(ValueError, match="adoption backup"),
            comfyui_data_guard(tmp_path, exclusive=True),
        ):
            pytest.fail("Selection was resolved outside the data guard")
        return {"comfyui": selected}

    def start(recipe: Recipe, _args: object) -> int:
        seen.append(recipe.image)
        with (
            pytest.raises(ValueError, match="adoption backup"),
            comfyui_data_guard(tmp_path, exclusive=True),
        ):
            pytest.fail("Start ran outside the data guard")
        return 0

    monkeypatch.setattr(launch, "discover_recipes", discover)
    monkeypatch.setattr(launch, "_launch_ready", start)
    monkeypatch.setattr(launch, "refresh_sudo_ticket", lambda: None)
    monkeypatch.setattr(launch, "require_ready", lambda *args: None)

    assert launch.main(["start", "comfyui", "--models", str(tmp_path)]) == 0
    assert seen == ["initial lookup", "comfyui:candidate"]


def test_comfyui_data_guard_rejects_redirected_lock_file(tmp_path: Path) -> None:
    target = tmp_path / "unrelated"
    target.write_text("preserve me")
    (tmp_path / ".comfyui-data.lock").symlink_to(target)

    with (
        pytest.raises(OSError, match=r"\.comfyui-data\.lock"),
        comfyui_data_guard(tmp_path, exclusive=True),
    ):
        pytest.fail("Guard followed an unexpected symlink")

    assert target.read_text() == "preserve me"


def test_serve_checks_mounted_device_probe_when_image_lock_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = ROOT / "runtimes/comfyui"
    serve = runpy.run_path(str(runtime / "scripts/serve.py"))
    monkeypatch.setattr(Path, "read_bytes", lambda _path: b"same build pins")
    probes = []

    def reject(command: list[str], **_kwargs: object) -> None:
        probes.append(Path(command[1]))
        raise subprocess.CalledProcessError(1, command, stderr="Expected one gfx1201 device")

    monkeypatch.setattr(subprocess, "run", reject)
    log = tmp_path / "server.log"
    args = ["--runtime-lock", "lock", "--port", "8188", "--models", str(tmp_path)]

    assert serve["main"](args, log=log) == 1
    assert probes == [runtime / "container/check_image.py"]
    assert "Expected one gfx1201 device" in log.read_text()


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
    assert command[-4:] == ["--port", "8188", "--models", "/opt/src/ComfyUI/models"]
    root = data / recipe.data_subpath
    for name in ("input", "output", "user"):
        assert f"type=bind,src={root / name},dst=/comfy-data/{name}" in command
    assert not any("dst=/opt/src/ComfyUI/models" in arg or "dst=/models" in arg for arg in command)

    prepare_start(recipe, options)

    assert not (data / "models").exists()
    assert not (root / "models").exists()
    assert all((root / name).is_dir() for name in ("input", "output", "user"))


@pytest.mark.parametrize("corrupt", [False, True])
def test_start_command_projects_only_verified_optional_files_into_comfyui_categories(
    tmp_path: Path, corrupt: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]
    recipe_config = tmp_path / "copied/config"
    recipe_config.mkdir(parents=True)
    options = resolve_launch_options(
        recipe, name="comfyui", models=tmp_path, logs=tmp_path / "logs"
    )
    pin = {
        "model_id": "smoke-id",
        "repository": "test/repo",
        "revision": "a" * 40,
        "filename": "smoke.safetensors",
        "size_bytes": 4,
        "sha256": hashlib.sha256(b"test").hexdigest(),
    }
    (recipe_config / "models.lock.json").write_text(json.dumps(pin))
    workflows = recipe_config / "workflows"
    workflows.mkdir()
    (workflows / "selected.lock.json").write_text(
        json.dumps(
            [
                {**pin, "model_id": "workflow-id", "filename": "vae/shape.safetensors"},
                {**pin, "model_id": "missing-id", "filename": "vae/optional.safetensors"},
            ]
        )
    )
    recipe = replace(recipe, directory=recipe_config.parent)
    restored = tmp_path / "models/workflow-id/vae/shape.safetensors"
    restored.parent.mkdir(parents=True)
    restored.write_bytes(b"fail" if corrupt else b"test")
    unrelated = tmp_path / "models/unrelated-id/other.safetensors"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"test")

    command = start_command(recipe, options, groups=[], uid=1000, gid=1000)

    mounts = [arg for arg in command if "dst=/opt/src/ComfyUI/models/" in arg]
    if corrupt:
        assert mounts == []
        warning = capsys.readouterr().err
        assert str(restored) in warning
        assert "prepare" in warning.lower()
    else:
        assert mounts == [
            f"type=bind,src={restored},dst=/opt/src/ComfyUI/models/vae/shape.safetensors,readonly"
        ]


@pytest.mark.parametrize("destination", [".cache", "recipes/comfyui/user"])
def test_prepare_start_rejects_writable_alias_of_shared_sources(
    tmp_path: Path, destination: str
) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]
    data = tmp_path / "data"
    source = data / "models/shared-model"
    source.mkdir(parents=True)
    alias = data / destination
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(source, target_is_directory=True)
    options = resolve_launch_options(
        recipe, name="comfyui", models=data, logs=data / "logs/comfyui"
    )

    with pytest.raises(ValueError, match="Redirected"):
        prepare_start(recipe, options)


def test_prepare_start_creates_removable_comfyui_directories_under_shared_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(ROOT / "recipes")["comfyui"]
    data, prefix = tmp_path / "data", tmp_path / "runtime"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    options = resolve_launch_options(
        recipe, name="comfyui", models=data, logs=data / "logs/comfyui"
    )
    previous = os.umask(0o002)
    try:
        prepare_start(recipe, options)
    finally:
        os.umask(previous)

    storage = data / "recipes/comfyui"
    directories = (
        storage.parent,
        storage,
        storage / "input",
        storage / "output",
        storage / "user",
        options.logs.parent,
        options.logs,
        prefix / "ownership/outputs",
    )
    assert all(directory.stat().st_mode & 0o022 == 0 for directory in directories)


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
    assert str(tmp_path / "models/sd-v1-5/v1-5-pruned-emaonly.safetensors") in prepared.detail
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

    monkeypatch.setattr(comfy, "local_urlopen", respond)
    saved = comfy.run_workflow("http://127.0.0.1:8188", graph, tmp_path, 5, "cold")

    assert saved.path == result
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
    reply = json.dumps(history).encode()
    monkeypatch.setattr(comfy, "local_urlopen", lambda *a, **kw: BytesIO(reply))

    with pytest.raises(ValueError, match=message):
        comfy.wait_for_history("http://127.0.0.1:8188", "job", time.monotonic() + 5)


def test_wait_for_history_times_out_when_job_stays_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 0.75, 1.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(comfy, "local_urlopen", lambda *a, **kw: BytesIO(b"{}"))

    with pytest.raises(TimeoutError, match="/history/job"):
        comfy.wait_for_history("http://127.0.0.1:8188", "job", 1.0)


@pytest.mark.parametrize("download", [b"checkpoint", b"wrongcheck"])
def test_prepare_checkpoint_publishes_only_verified_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, download: bytes
) -> None:
    payload = b"checkpoint"
    checkpoint = models.Checkpoint(
        "test/repo",
        "a" * 40,
        "fixture.safetensors",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
        model_id="test-source",
    )
    target = checkpoint.path(tmp_path)

    class Response(BytesIO):
        status = 200

    monkeypatch.setattr(models, "urlopen", lambda *a, **kw: Response(download))

    if download == payload:
        models.prepare_checkpoint(checkpoint, tmp_path)
        assert target.read_bytes() == payload
    else:
        with pytest.raises(ValueError, match="checksum"):
            models.prepare_checkpoint(checkpoint, tmp_path)
        assert list(target.parent.iterdir()) == []


def test_check_prepare_refuses_download_while_data_root_is_excluded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lifecycle_locks import data_guard

    monkeypatch.setattr("sys.argv", ["check_comfyui.py", "--prepare", "--models", str(tmp_path)])
    monkeypatch.setattr(comfy, "prepare_checkpoint", lambda *_: pytest.fail("Download started"))

    with data_guard(tmp_path, exclusive=True), pytest.raises(SystemExit) as result:
        comfy.main()

    assert result.value.code == 1
    assert "Operation is busy" in capsys.readouterr().err
    assert not (tmp_path / "recipes").exists()
