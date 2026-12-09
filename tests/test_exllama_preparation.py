"""Check model download integrity without the Hub or model weights."""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RECIPE_SCRIPTS = Path(__file__).resolve().parents[1] / "runtimes" / "exllamav3-tabbyapi" / "scripts"

ARTIFACT = "model.safetensors"
PAYLOAD = b"tiny model fixture"
CHECKSUM = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture
def preparation(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(RECIPE_SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "exllama_preparation", RECIPE_SCRIPTS / "prepare_models.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("action", "manifest", "message"),
    [
        ("download", "[]", "must contain a JSON object"),
        ("quantize-draft", "null", "must contain a JSON object"),
        ("download", "{\n  invalid", "invalid JSON at line 2"),
    ],
)
def test_cli_rejects_invalid_launch_manifest_before_preparing_models(
    tmp_path: Path,
    preparation: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    manifest: str,
    message: str,
) -> None:
    recipe = tmp_path / "recipe"
    config = recipe / "config"
    config.mkdir(parents=True)
    launch = config / "launch.json"
    launch.write_text(manifest)
    models = tmp_path / "models"
    monkeypatch.setattr(
        sys, "argv", ["prepare_models.py", "--recipe", str(recipe), "--models", str(models), action]
    )

    with pytest.raises(SystemExit) as error:
        preparation.cli()

    assert error.value.code == 2
    diagnostic = capsys.readouterr().err
    assert str(launch) in diagnostic
    assert message in diagnostic
    assert not models.exists()


@pytest.fixture
def model_spec() -> dict[str, str | list[str]]:
    return {
        "repo_id": "example/model",
        "revision": "locked",
        "directory": "model",
        "files": [ARTIFACT],
    }


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    def unexpected_request(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected remote request")

    module = ModuleType("huggingface_hub")
    module.__dict__.update(HfApi=unexpected_request, hf_hub_download=unexpected_request)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def stage_download(hub: ModuleType, *, checksum: str, revision: str = "locked") -> None:
    artifact = SimpleNamespace(
        rfilename=ARTIFACT, size=len(PAYLOAD), lfs=SimpleNamespace(sha256=checksum)
    )
    hub.__dict__["HfApi"] = lambda: SimpleNamespace(
        model_info=lambda *args, **kwargs: SimpleNamespace(sha=revision, siblings=[artifact])
    )

    def copy_artifact(repo_id: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert (repo_id, filename, revision) == ("example/model", ARTIFACT, "locked")
        path = local_dir / filename
        path.write_bytes(PAYLOAD)
        return str(path)

    hub.__dict__["hf_hub_download"] = copy_artifact


def test_download_publishes_receipt_when_artifact_matches_lock(
    tmp_path: Path,
    model_spec: dict[str, str | list[str]],
    preparation: ModuleType,
    hub: ModuleType,
) -> None:
    stage_download(hub, checksum=CHECKSUM)

    preparation.download(tmp_path, model_spec)

    destination = tmp_path / "model"
    assert (destination / ARTIFACT).read_bytes() == PAYLOAD
    assert json.loads((destination / "prepared.json").read_text()) == {
        "source": model_spec,
        "sha256": {ARTIFACT: CHECKSUM},
    }


def test_download_reuses_verified_artifact_without_contacting_hub(
    tmp_path: Path,
    model_spec: dict[str, str | list[str]],
    preparation: ModuleType,
    hub: ModuleType,
) -> None:
    destination = tmp_path / "model"
    destination.mkdir()
    (destination / "source.json").write_text(json.dumps(model_spec))
    (destination / ARTIFACT).write_bytes(PAYLOAD)
    receipt = json.dumps({"source": model_spec, "sha256": {ARTIFACT: CHECKSUM}})
    (destination / "prepared.json").write_text(receipt)

    preparation.download(tmp_path, model_spec)

    assert (destination / ARTIFACT).read_bytes() == PAYLOAD
    assert (destination / "prepared.json").read_text() == receipt


def test_download_rejects_unlocked_revision_without_publishing_receipt(
    tmp_path: Path,
    model_spec: dict[str, str | list[str]],
    preparation: ModuleType,
    hub: ModuleType,
) -> None:
    hub.__dict__["HfApi"] = lambda: SimpleNamespace(
        model_info=lambda *args, **kwargs: SimpleNamespace(sha="different")
    )

    with pytest.raises(RuntimeError, match="different model revision"):
        preparation.download(tmp_path, model_spec)

    assert not (tmp_path / "model/prepared.json").exists()


def test_download_rejects_corrupt_artifact_without_publishing_receipt(
    tmp_path: Path,
    model_spec: dict[str, str | list[str]],
    preparation: ModuleType,
    hub: ModuleType,
) -> None:
    stage_download(hub, checksum="0" * 64)

    with pytest.raises(RuntimeError, match="LFS checksum mismatch"):
        preparation.download(tmp_path, model_spec)

    assert not (tmp_path / "model/prepared.json").exists()


def test_local_upgrade_reuses_converted_draft_without_original_weights(
    tmp_path: Path, preparation: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = {"directory": "target", "files": ["config.json", ARTIFACT]}
    source = {"directory": "original", "files": ["config.json", ARTIFACT]}
    draft = {"directory": "converted", "work_directory": "work", "arguments": ["-b", "3.0"]}
    lock = {"target": target, "draft": source, "conversion": draft}
    old_build = {"torch_version": "old"}
    new_build = {"torch_version": "new"}
    donor = tmp_path / "prepared/v1.0.0/converted"
    for folder in (tmp_path / "target", donor):
        folder.mkdir(parents=True)
        (folder / "config.json").write_text("{}")
        (folder / ARTIFACT).write_bytes(PAYLOAD)
    sums = {"config.json": hashlib.sha256(b"{}").hexdigest(), ARTIFACT: CHECKSUM}
    (tmp_path / "target/prepared.json").write_text(json.dumps({"source": target, "sha256": sums}))
    old_receipt = {
        "source": source,
        "build": old_build,
        "arguments": ["-d", "0", "-b", "3.0"],
        "sha256": sums,
    }
    (donor / "prepared.json").write_text(json.dumps(old_receipt))
    monkeypatch.setattr(preparation, "quantize", lambda *args: pytest.fail("unexpected converter"))

    preparation.prepare_local(tmp_path, tmp_path / "prepared/v1.0.1", "v1.0.0", lock, new_build)

    output = tmp_path / "prepared/v1.0.1/converted"
    assert (output / ARTIFACT).samefile(donor / ARTIFACT)
    assert not (output / "config.json").samefile(donor / "config.json")
    new_receipt = json.loads((output / "prepared.json").read_text())
    assert new_receipt["build"] == new_build
    assert new_receipt["producer"] == old_build
    assert json.loads((donor / "prepared.json").read_text()) == old_receipt
    assert not (tmp_path / "original").exists()


def test_local_upgrade_rebuilds_only_draft_when_quantization_changes(
    tmp_path: Path, preparation: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = {"directory": "target", "files": ["config.json", ARTIFACT]}
    source = {"directory": "original", "files": ["config.json", ARTIFACT]}
    conversion = {"directory": "converted", "work_directory": "work", "arguments": ["-b", "4.0"]}
    lock = {"target": target, "draft": source, "conversion": conversion}
    manifest = {
        "source": source,
        "build": {"engine": "old"},
        "arguments": ["-b", "3.0"],
        "sha256": {"config.json": hashlib.sha256(b"{}").hexdigest(), ARTIFACT: CHECKSUM},
    }
    target_manifest = {"source": target, "sha256": manifest["sha256"]}
    donor = tmp_path / "prepared/v1.0.0/converted"
    for folder, receipt in ((tmp_path / "target", target_manifest), (donor, manifest)):
        folder.mkdir(parents=True)
        (folder / "config.json").write_text("{}")
        (folder / ARTIFACT).write_bytes(PAYLOAD)
        (folder / "prepared.json").write_text(json.dumps(receipt))
    build = {"engine": "new"}

    def quantize(root: Path, stage: Path, inputs: object, image: object) -> None:
        assert (root, inputs, image) == (tmp_path, lock, build)
        output = stage / "converted"
        output.mkdir()
        (output / "config.json").write_text("{}")
        (output / ARTIFACT).write_bytes(b"converted anew")
        checksums = {
            "config.json": hashlib.sha256(b"{}").hexdigest(),
            ARTIFACT: hashlib.sha256(b"converted anew").hexdigest(),
        }
        (output / "prepared.json").write_text(
            json.dumps(
                {
                    **manifest,
                    "build": build,
                    "arguments": conversion["arguments"],
                    "sha256": checksums,
                }
            )
        )

    monkeypatch.setattr(preparation, "quantize", quantize)

    preparation.prepare_local(tmp_path, tmp_path / "prepared/v1.0.1", "v1.0.0", lock, build)

    assert (tmp_path / "prepared/v1.0.1/converted" / ARTIFACT).read_bytes() == b"converted anew"
    assert (tmp_path / "target" / ARTIFACT).read_bytes() == PAYLOAD
    assert (donor / ARTIFACT).read_bytes() == PAYLOAD


def test_download_reuses_lfs_weights_from_another_recipe(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType, model_spec: dict[str, str | list[str]]
) -> None:
    old = tmp_path / "recipes/donor/models/elsewhere.gguf"
    old.parent.mkdir(parents=True)
    old.write_bytes(PAYLOAD)
    root = tmp_path / "recipes/new"
    root.mkdir()
    stage_download(hub, checksum=CHECKSUM)
    hub.__dict__["hf_hub_download"] = lambda *a, **kw: pytest.fail("Unexpected payload download")

    preparation.download(root, model_spec, tmp_path)

    assert (root / "model" / ARTIFACT).samefile(old)


@pytest.fixture
def conversion_lock() -> dict[str, object]:
    return {
        "target": {"directory": "target", "files": ["config.json", ARTIFACT]},
        "draft": {"directory": "original", "files": ["config.json", ARTIFACT]},
        "conversion": {
            "directory": "converted",
            "work_directory": "work",
            "arguments": ["-b", "3.0"],
        },
    }


@pytest.fixture
def converter(
    tmp_path: Path,
    preparation: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    conversion_lock: dict[str, object],
) -> ModuleType:
    import argparse

    source = tmp_path / "original"
    source.mkdir()
    (source / "config.json").write_text("{}")
    (source / ARTIFACT).write_bytes(PAYLOAD)
    (source / "prepared.json").write_text(
        json.dumps(
            {
                "source": conversion_lock["draft"],
                "sha256": {"config.json": hashlib.sha256(b"{}").hexdigest(), ARTIFACT: CHECKSUM},
            }
        )
    )
    parser = argparse.ArgumentParser()
    for flag in ("-i", "-o", "-w", "-d", "-b"):
        parser.add_argument(flag)
    module = ModuleType("exllamav3.conversion.convert_model")

    def convert(args: argparse.Namespace, state: object) -> None:
        output, work = Path(args.o), Path(args.w)
        output.mkdir(parents=True)
        work.mkdir(parents=True)
        (work / "checkpoint").write_text("working state")
        (output / "config.json").write_text("{}")
        (output / ARTIFACT).write_bytes(PAYLOAD)

    module.__dict__.update(
        parser=parser, prepare=lambda args: (args, None, True, None), main=convert
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(preparation.gpu, "selected_device", lambda: (0, None))
    return module


def test_quantize_reuses_verified_output_without_source_or_gpu(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    build = {"engine": "locked"}
    preparation.quantize(tmp_path, tmp_path, conversion_lock, build)
    receipt = tmp_path / "converted/prepared.json"
    before = receipt.read_bytes(), receipt.stat().st_mtime_ns
    shutil.rmtree(tmp_path / "original")
    monkeypatch.setattr(preparation.gpu, "selected_device", lambda: pytest.fail("GPU accessed"))
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion rerun"))

    preparation.quantize(tmp_path, tmp_path, conversion_lock, build)

    assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == before
    assert (tmp_path / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not (tmp_path / "work").exists()
    assert not (tmp_path / ".converted.partial").exists()


def test_quantize_retries_owned_staging_without_publishing_failed_output(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    succeed = converter.main

    def fail(args: object, state: object) -> None:
        succeed(args, state)
        raise RuntimeError("conversion interrupted")

    monkeypatch.setattr(converter, "main", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        preparation.quantize(tmp_path, tmp_path, conversion_lock, {"engine": "locked"})
    assert not (tmp_path / "converted").exists()
    assert (tmp_path / ".converted.partial/preparing.json").is_file()
    monkeypatch.setattr(converter, "main", succeed)

    preparation.quantize(tmp_path, tmp_path, conversion_lock, {"engine": "locked"})

    assert (tmp_path / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not (tmp_path / ".converted.partial").exists()
    assert not (tmp_path / "work").exists()


def test_prepare_downloads_skips_draft_when_disabled(
    tmp_path: Path,
    preparation: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[object] = []
    monkeypatch.setattr(preparation, "download", lambda root, spec, data: requested.append(spec))
    monkeypatch.setattr(
        preparation, "conversion_is_prepared", lambda *args: pytest.fail("Draft checked")
    )

    preparation.prepare_downloads(tmp_path, tmp_path, conversion_lock, {}, use_draft=False)

    assert requested == [conversion_lock["target"]]


def test_prepare_downloads_skips_source_when_converted_draft_is_valid(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build = {"engine": "locked"}
    preparation.quantize(tmp_path, tmp_path, conversion_lock, build)
    requested: list[object] = []
    monkeypatch.setattr(preparation, "download", lambda root, spec, data: requested.append(spec))

    preparation.prepare_downloads(tmp_path, tmp_path, conversion_lock, build)

    assert requested == [conversion_lock["target"]]


def test_prepare_downloads_requests_source_when_converted_draft_is_missing(
    tmp_path: Path,
    preparation: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[object] = []
    monkeypatch.setattr(preparation, "download", lambda root, spec, data: requested.append(spec))

    preparation.prepare_downloads(tmp_path, tmp_path, conversion_lock, {})

    assert requested == [conversion_lock["target"], conversion_lock["draft"]]


def test_cli_downloads_only_target_when_drafting_is_disabled(
    tmp_path: Path,
    preparation: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe = tmp_path / "recipe"
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/launch.json").write_text('{"runtime":"exllamav3-tabbyapi"}')
    (recipe / "config/models.lock.json").write_text(json.dumps(conversion_lock))
    read_object = preparation.exl3_layout.read_object

    def read_lock(path: Path) -> object:
        if path.name == "versions.lock.json":
            return {"engine": "locked"}
        return read_object(path)

    monkeypatch.setattr(preparation.exl3_layout, "read_object", read_lock)
    requested: list[object] = []
    monkeypatch.setattr(preparation, "download", lambda root, spec, data: requested.append(spec))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_models.py",
            "--recipe",
            str(recipe),
            "--models",
            str(tmp_path / "models"),
            "download",
            "--no-draft",
        ],
    )

    preparation.cli()

    assert requested == [conversion_lock["target"]]


@pytest.mark.parametrize("explicit_root", [False, True])
def test_prepare_wrapper_forwards_no_draft_without_probing_gpu(
    tmp_path: Path,
    explicit_root: bool,
) -> None:
    import os
    import subprocess

    binaries = tmp_path / "bin"
    binaries.mkdir()
    python = binaries / "python3"
    python.write_text(
        '#!/bin/sh\nset -eu\ncase "$1" in\n'
        '  */exl3_layout.py) printf "example:pinned\\n";;\n'
        '  */paths.py) printf "%s\\n" "$LLM_RECIPES_HOME";;\n'
        '  */prepare_models.py) printf "%s\\n" "$@";;\n'
        '  *) echo "unexpected GPU or Python call" >&2; exit 99;;\nesac\n'
    )
    sudo = binaries / "sudo"
    sudo.write_text('#!/bin/sh\nset -eu\nprintf "%s\\n" "$@"\n')
    python.chmod(0o755)
    sudo.chmod(0o755)
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    models = tmp_path / "models"
    environment = {
        **os.environ,
        "PATH": f"{binaries}:{os.defpath}",
        "LLM_RECIPES_HOME": str(models),
        "LLM_RECIPES_PYTHON": str(python),
    }
    command = ["bash", str(RECIPE_SCRIPTS / "prepare-models.sh"), str(recipe), "download"]
    if explicit_root:
        command.append(str(models))
    command.append("--no-draft")

    result = subprocess.run(
        command,
        check=False,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-2:] == ["download", "--no-draft"]
    assert str(models) in result.stdout
    assert "--host" in result.stdout.splitlines()


@pytest.mark.parametrize(
    ("location", "message"),
    [("converted", "Cannot read"), ("work", "Unowned"), (".converted.partial", "Cannot verify")],
)
def test_quantize_preserves_unknown_artifacts_without_running_converter(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    message: str,
) -> None:
    unknown = tmp_path / location
    unknown.mkdir()
    (unknown / "keep").write_bytes(PAYLOAD)
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion started"))

    with pytest.raises(ValueError, match=message):
        preparation.quantize(tmp_path, tmp_path, conversion_lock, {"engine": "locked"})

    assert (unknown / "keep").read_bytes() == PAYLOAD
    assert sorted(path.name for path in unknown.iterdir()) == ["keep"]


def test_quantize_preserves_shared_payload_when_verification_fails(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    build = {"engine": "locked"}
    preparation.quantize(tmp_path, tmp_path, conversion_lock, build)
    weight = tmp_path / "converted" / ARTIFACT
    donor = tmp_path / "donor.safetensors"
    os.link(weight, donor)
    modified = weight.stat()
    weight.write_bytes(b"x" * len(PAYLOAD))
    os.utime(weight, ns=(modified.st_atime_ns, modified.st_mtime_ns))
    receipt = (tmp_path / "converted/prepared.json").read_bytes()
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion started"))

    with pytest.raises(ValueError, match="checksum"):
        preparation.quantize(tmp_path, tmp_path, conversion_lock, build)

    assert weight.samefile(donor)
    assert weight.read_bytes() == b"x" * len(PAYLOAD)
    assert (tmp_path / "converted/prepared.json").read_bytes() == receipt


def test_local_upgrade_publishes_staged_conversion_without_intermediate_directories(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "config.json").write_text("{}")
    (target / ARTIFACT).write_bytes(PAYLOAD)
    (target / "prepared.json").write_text(
        json.dumps(
            {
                "source": conversion_lock["target"],
                "sha256": {"config.json": hashlib.sha256(b"{}").hexdigest(), ARTIFACT: CHECKSUM},
            }
        )
    )
    output = tmp_path / "prepared/v1.0.0"

    preparation.prepare_local(tmp_path, output, "base", conversion_lock, {"engine": "locked"})

    assert sorted(path.name for path in output.iterdir()) == ["converted"]
    assert (output / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not list((tmp_path / "prepared").glob(".*.partial"))


def test_cli_host_download_uses_selected_image_and_shared_data_mount(
    tmp_path: Path,
    preparation: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from lifecycle_locks import data_guard

    recipe = tmp_path / "recipe"
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/launch.json").write_text('{"runtime":"exllamav3-tabbyapi"}')
    models = tmp_path / "models"
    image = "sha256:" + "a" * 64
    monkeypatch.setenv("LLM_RECIPES_RUNTIME_IMAGE", image)
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[2:4] == ["context", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "unix:///tmp/engine.sock\n")
        if "info" in command:
            return subprocess.CompletedProcess(command, 0, "local-engine\n")
        if command[4] == "create":
            with (
                pytest.raises(ValueError, match="Operation is busy"),
                data_guard(models, exclusive=False),
            ):
                pytest.fail("Unprotected create")
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, "c" * 64)
        assert command[4:7] == ["container", "start", "--attach"]
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("writer_intents.subprocess.run", run)
    monkeypatch.setattr("writer_intents.retire_preparation_container", lambda *a, **kw: None)
    monkeypatch.setattr("launcher.gpu_groups", lambda: pytest.fail("GPU probed"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_models.py",
            "--host",
            "--recipe",
            str(recipe),
            "--models",
            str(models),
            "download",
            "--no-draft",
        ],
    )

    with pytest.raises(SystemExit) as result:
        preparation.cli()

    assert result.value.code == 0
    assert len(commands) == 1
    assert image in commands[0]
    assert f"type=bind,src={models},dst=/models" in commands[0]
    assert commands[0][-2:] == ["download", "--no-draft"]
    assert models.is_dir()
