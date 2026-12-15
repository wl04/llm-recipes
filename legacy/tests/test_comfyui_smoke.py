import hashlib
import json
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import comfyui_smoke as smoke
import pytest
from check_comfyui import Generation
from launcher import Recipe, discover_recipes, file_sha256, resolve_launch_options, start_command

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "sha256:" + "a" * 64


class Response(BytesIO):
    status = 200


@pytest.fixture
def recipe(tmp_path: Path) -> Recipe:
    shutil.copytree(ROOT / "recipes/comfyui", tmp_path / "recipes/comfyui")
    shutil.copytree(ROOT / "runtimes/comfyui", tmp_path / "runtimes/comfyui")
    model_lock = tmp_path / "recipes/comfyui/config/models.lock.json"
    pin = json.loads(model_lock.read_text())
    pin.update(size_bytes=10, sha256=hashlib.sha256(b"checkpoint").hexdigest())
    model_lock.write_text(json.dumps(pin))
    model = tmp_path / "live/models/sd-v1-5" / pin["filename"]
    model.parent.mkdir(parents=True)
    model.write_bytes(b"checkpoint")
    return discover_recipes(tmp_path / "recipes", local=False)["comfyui"]


def test_checked_checkpoint_identifies_selected_recipe_in_preparation_hint(
    recipe: Recipe,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Prepare the pinned checkpoint") as error:
        smoke.checked_checkpoint(recipe, tmp_path / "missing-models")

    message = str(error.value)
    assert "prepare_comfyui_models.py" in message
    assert "--recipe" in message
    assert str(recipe.directory) in message
    assert "--smoke" in message


@pytest.mark.parametrize("module", ["launcher.py", "baseline/lifecycle.py"])
def test_fingerprint_changes_when_only_the_host_launch_code_changes(
    recipe: Recipe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    live = tmp_path / "live"
    host_module = ROOT / "scripts" / module
    digests: dict[Path, str] = {}
    original_digest = file_sha256
    monkeypatch.setattr(
        smoke,
        "file_sha256",
        lambda path: (
            original_digest(path) if path.is_relative_to(live) else digests.get(path, "a" * 64)
        ),
    )
    before = smoke.fingerprint(recipe, live)

    digests[host_module] = "f" * 64

    assert smoke.fingerprint(recipe, live) != before


@pytest.mark.parametrize("missing_workflow", [False, True])
def test_smoke_requires_files_to_survive_container_recreation(
    recipe: Recipe, missing_workflow: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts: list[Path] = []
    stops: list[Path] = []
    files: dict[str, bytes] = {}
    png = b"verified image data"
    live = tmp_path / "live"

    @contextmanager
    def running(_recipe: Recipe, image: str, models: Path, data: Path, logs: Path) -> Iterator[str]:
        assert image == IMAGE
        assert models == live
        assert data != live
        assert logs.parent.parent == data.parent
        assert list(data.rglob("*.safetensors")) == []
        starts.append(data)
        try:
            yield "http://127.0.0.1:8188"
        finally:
            stops.append(data)

    def generation(
        _recipe: Recipe, _base: str, models: Path, data: Path, _timeout: float
    ) -> tuple[Generation, ...]:
        assert models == live
        output = data / "output/smoke"
        output.mkdir(parents=True)
        results = []
        for phase in ("cold", "warm"):
            path = output / f"{phase}.png"
            path.write_bytes(png + phase.encode())
            results.append(Generation(path, phase, 1.5, 42))
        return tuple(results)

    def respond(request: Request | str, *, timeout: float) -> Response:
        assert timeout > 0
        if isinstance(request, Request):
            assert isinstance(request.data, bytes)
            if request.selector == "/upload/image":
                assert b'filename="upgrade-smoke.png"' in request.data
                assert png + b"cold" in request.data
                files["upload"] = png + b"cold"
                return Response(b'{"name":"upgrade-smoke.png","type":"input","subfolder":""}')
            assert request.selector == smoke.WORKFLOW_ROUTE
            files["workflow"] = request.data
            return Response()
        assert len(starts) == 2
        url = urlsplit(request)
        if url.path == smoke.WORKFLOW_ROUTE:
            return Response(b"" if missing_workflow else files["workflow"])
        query = parse_qs(url.query)
        if query["type"] == ["input"]:
            return Response(files["upload"])
        assert query["subfolder"] == ["smoke"]
        (filename,) = query["filename"]
        return Response(png + Path(filename).stem.encode())

    monkeypatch.setattr(smoke, "running", running)
    monkeypatch.setattr(smoke, "maintain_sudo_ticket", lambda _: nullcontext())
    monkeypatch.setattr(smoke, "check_service", lambda *a: {"system": "expected GPU"})
    monkeypatch.setattr(smoke, "check_generation", generation)
    monkeypatch.setattr(smoke, "local_urlopen", respond)

    if missing_workflow:
        with pytest.raises(ValueError, match="did not retain"):
            smoke.run(recipe, live, IMAGE, "v1.2.3", inputs_sha256="test")
        assert list(live.rglob("acceptance.json")) == []
    else:
        receipt = smoke.run(recipe, live, IMAGE, "v1.2.3", inputs_sha256="test")
        report = json.loads(receipt.read_text())
        assert report["image_id"] == IMAGE
        assert report["recreation_verified"]
        assert [job["job"] for job in report["jobs"]] == ["cold", "warm"]

    assert len(starts) == 2
    assert starts[0] == starts[1]
    assert stops == starts
    assert not (live / "recipes/comfyui/output").exists()


def test_gpu_vram_reads_pinned_architecture_instead_of_the_largest_device(tmp_path: Path) -> None:
    for name, device, capacity, used in (
        ("0000:03:00.0", "0x7550", 16, 2),
        ("0000:04:00.0", "0x5555", 32, 8),
    ):
        pci = tmp_path / name
        pci.mkdir()
        (pci / "vendor").write_text("0x1002")
        (pci / "device").write_text(device)
        (pci / "mem_info_vram_total").write_text(str(capacity * 1024**3))
        (pci / "mem_info_vram_used").write_text(str(used * 1024**3))

    assert smoke.gpu_vram_gib("gfx1201", tmp_path) == 2.0


def test_running_stops_owned_container_when_it_reports_the_wrong_image(
    recipe: Recipe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle: Any = Mock()
    lifecycle.start.return_value.meta = {"image_id": "sha256:" + "b" * 64}
    control = Mock(return_value=lifecycle)
    monkeypatch.setattr(smoke, "ContainerControl", control)

    with (
        pytest.raises(ValueError, match="different image"),
        smoke.running(recipe, IMAGE, tmp_path / "live", tmp_path / "trial", tmp_path / "logs"),
    ):
        pytest.fail("Unexpected running server")

    lifecycle.stop.assert_called_once_with()
    selected, options = control.call_args.args
    command = start_command(selected, options, groups=[], uid=1000, gid=1000)
    source = smoke.checked_checkpoint(recipe, tmp_path / "live")
    destination = f"/opt/src/ComfyUI/models/checkpoints/{source.name}"
    assert f"type=bind,src={source},dst={destination},readonly" in command
    assert f"type=bind,src={tmp_path}/trial/recipes/comfyui/user,dst=/comfy-data/user" in command


def test_start_facts_reports_isolated_writable_mounts_for_comfyui_trial(
    recipe: Recipe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import launcher

    live = tmp_path / "live"
    trial = tmp_path / "trial"
    logs = trial / "logs"
    lifecycle = Mock()
    lifecycle.start.return_value.meta = {"image_id": IMAGE}
    control = Mock(return_value=lifecycle)
    monkeypatch.setattr(smoke, "ContainerControl", control)
    facts = Mock(
        side_effect=lambda recipe, options, **_: launcher.start_facts(
            recipe, options, host={}, image={}, started_at="now"
        )
    )
    monkeypatch.setattr(smoke, "record_start_facts", facts)
    with smoke.running(recipe, IMAGE, live, trial, logs):
        configure = control.call_args.kwargs
        result = configure["record_facts"](Mock(container_id="container", image_id=IMAGE), Mock())

    assert facts.call_args.args[1] == control.call_args.args[1]
    assert result["mounts"]["models"] == str(live)
    assert result["mounts"]["cache"] == str(trial / ".cache")
    assert result["mounts"]["user"] == str(trial / "recipes/comfyui/user")


def test_start_command_refuses_damaged_optional_checkpoint_for_trial(
    recipe: Recipe, tmp_path: Path
) -> None:
    live = tmp_path / "live"
    checkpoint = smoke.checked_checkpoint(recipe, live)
    checkpoint.write_bytes(b"wrongcheck")
    options = resolve_launch_options(recipe, name="smoke", models=live, logs=tmp_path / "logs")
    options = replace(options, comfyui_trial_data=tmp_path / "trial")

    with pytest.raises(ValueError, match="checksum"):
        start_command(recipe, options, groups=[], uid=1000, gid=1000)


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.parametrize("truncated", [False, True])
def test_run_distinguishes_generation_failure_when_exact_isolate_cleanup_fails(
    recipe: Recipe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_fails: bool,
    truncated: bool,
) -> None:
    from trial_process import StoppedTrialFailure

    lifecycle = Mock()
    lifecycle.start.return_value.meta = {"image_id": IMAGE}
    if cleanup_fails:
        lifecycle.stop.side_effect = ValueError("cleanup failed")
    monkeypatch.setattr(smoke, "ContainerControl", lambda *args, **kwargs: lifecycle)
    monkeypatch.setattr(smoke, "maintain_sudo_ticket", lambda _: nullcontext())
    monkeypatch.setattr(smoke, "check_service", lambda *args: {})
    generation_error = (
        IncompleteRead(b"partial", 8) if truncated else ValueError("generation failed")
    )
    monkeypatch.setattr(smoke, "check_generation", Mock(side_effect=generation_error))

    message = "cleanup failed" if cleanup_fails else str(generation_error)
    with pytest.raises(ValueError, match=re.escape(message)) as error:
        smoke.run(recipe, tmp_path / "live", IMAGE, "test", inputs_sha256="test")

    assert isinstance(error.value, StoppedTrialFailure) is not cleanup_fails
    assert message in str(error.value)
    lifecycle.stop.assert_called_once_with()
    assert list(tmp_path.rglob("acceptance.json")) == []
