"""Check model download integrity without the Hub or model weights."""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from exl3_fixtures import (
    ARTIFACT,
    PAYLOAD,
    SOURCE_FILES,
    locked_source,
    restore_source,
    write_conversion,
)

RECIPE_SCRIPTS = Path(__file__).resolve().parents[1] / "runtimes" / "exllamav3-tabbyapi" / "scripts"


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
def hub(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    def unexpected_request(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected remote request")

    module = ModuleType("huggingface_hub")
    module.__dict__.update(HfApi=unexpected_request, hf_hub_download=unexpected_request)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


@pytest.mark.parametrize("corrupt", [False, True])
def test_prepare_downloads_fetches_only_approved_missing_file_from_pinned_revision(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType, corrupt: bool
) -> None:
    spec = locked_source("shared-model")
    bundle = restore_source(tmp_path, "shared-model", {"config.json": b"{}", ARTIFACT: PAYLOAD})
    prepared = tmp_path / "recipes/example/prepared/base"
    calls: list[str] = []

    def copy_artifact(repo_id: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert (repo_id, revision) == (spec["repo_id"], spec["revision"])
        assert not local_dir.is_relative_to(bundle)
        calls.append(filename)
        path = local_dir / filename
        expected = SOURCE_FILES[filename]
        path.write_bytes(b"!" * len(expected) if corrupt else expected)
        return str(path)

    hub.__dict__["hf_hub_download"] = copy_artifact
    approved = ("shared-model/tokenizer.json",)
    if corrupt:
        with pytest.raises(ValueError, match=r"Checksum mismatch.*tokenizer\.json"):
            preparation.prepare_downloads(
                tmp_path, prepared, {"target": spec}, {}, use_draft=False, approved=approved
            )
        assert not (bundle / "tokenizer.json").exists()
    else:
        preparation.prepare_downloads(
            tmp_path, prepared, {"target": spec}, {}, use_draft=False, approved=approved
        )
        assert (bundle / "tokenizer.json").read_bytes() == SOURCE_FILES["tokenizer.json"]
    assert calls == ["tokenizer.json"]
    assert (bundle / ARTIFACT).read_bytes() == PAYLOAD


def test_prepare_downloads_rejects_file_missing_after_approval(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType
) -> None:
    spec = locked_source("target")
    bundle = restore_source(tmp_path, "target", {"config.json": b"{}"})

    with pytest.raises(ValueError, match="unapproved missing files"):
        preparation.prepare_downloads(
            tmp_path,
            tmp_path / "recipes/example/prepared/base",
            {"target": spec},
            {},
            use_draft=False,
            approved=(f"target/{ARTIFACT}",),
        )

    assert sorted(path.name for path in bundle.iterdir()) == ["config.json"]


def test_prepare_local_reuses_same_recipe_draft_without_original_weights(
    tmp_path: Path,
    preparation: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    conversion_lock: dict[str, object],
) -> None:
    restore_source(tmp_path, "target")
    prepared = tmp_path / "recipes/example/prepared"
    donor = prepared / "v1.0.0/converted"
    write_conversion(donor, conversion_lock, {"engine": "old"})
    old_receipt = (donor / "prepared.json").read_bytes()
    monkeypatch.setattr(preparation, "quantize", lambda *args: pytest.fail("unexpected converter"))

    preparation.prepare_local(
        tmp_path, prepared / "v1.0.1", "v1.0.0", conversion_lock, {"engine": "new"}
    )

    output = prepared / "v1.0.1/converted"
    assert (output / ARTIFACT).samefile(donor / ARTIFACT)
    assert not (output / "config.json").samefile(donor / "config.json")
    new_receipt = json.loads((output / "prepared.json").read_text())
    assert new_receipt["build"] == {"engine": "new"}
    assert new_receipt["producer"] == {"engine": "old"}
    assert (donor / "prepared.json").read_bytes() == old_receipt
    assert not (tmp_path / "models/original").exists()


def test_prepare_local_rebuilds_only_draft_when_quantization_changes(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
) -> None:
    prepared = tmp_path / "recipes/example/prepared"
    donor = prepared / "v1.0.0/converted"
    write_conversion(donor, conversion_lock, {"engine": "old"})
    candidate = {
        **conversion_lock,
        "conversion": {
            "directory": "converted",
            "work_directory": "work",
            "arguments": ["-b", "4.0"],
        },
    }

    preparation.prepare_local(tmp_path, prepared / "v1.0.1", "v1.0.0", candidate, {"engine": "new"})

    output = prepared / "v1.0.1/converted"
    assert not (output / ARTIFACT).samefile(donor / ARTIFACT)
    assert json.loads((output / "prepared.json").read_text())["arguments"][-2:] == ["-b", "4.0"]
    assert (tmp_path / "models/target" / ARTIFACT).read_bytes() == PAYLOAD


@pytest.fixture
def conversion_lock() -> dict[str, object]:
    return {
        "target": locked_source("target"),
        "draft": locked_source("original"),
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
) -> ModuleType:
    import argparse

    restore_source(tmp_path, "target")
    restore_source(tmp_path, "original")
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

    prepared = tmp_path / "recipes/example/prepared/base"
    build = {"engine": "locked"}
    preparation.quantize(tmp_path, prepared, conversion_lock, build)
    receipt = prepared / "converted/prepared.json"
    before = receipt.read_bytes(), receipt.stat().st_mtime_ns
    shutil.rmtree(tmp_path / "models/original")
    monkeypatch.setattr(preparation.gpu, "selected_device", lambda: pytest.fail("GPU accessed"))
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion rerun"))

    preparation.quantize(tmp_path, prepared, conversion_lock, build)

    assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == before
    assert (prepared / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not (prepared / "work").exists()
    assert not (prepared / ".converted.partial").exists()


def test_quantize_retries_owned_staging_without_publishing_failed_output(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = tmp_path / "recipes/example/prepared/base"
    succeed = converter.main

    def fail(args: object, state: object) -> None:
        succeed(args, state)
        raise RuntimeError("conversion interrupted")

    monkeypatch.setattr(converter, "main", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        preparation.quantize(tmp_path, prepared, conversion_lock, {"engine": "locked"})
    assert not (prepared / "converted").exists()
    assert (prepared / ".converted.partial/preparing.json").is_file()
    monkeypatch.setattr(converter, "main", succeed)

    preparation.quantize(tmp_path, prepared, conversion_lock, {"engine": "locked"})

    assert (prepared / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not (prepared / ".converted.partial").exists()
    assert not (prepared / "work").exists()


@pytest.mark.parametrize("use_draft", [False, True])
def test_prepare_downloads_skips_original_draft_when_conversion_is_not_needed(
    tmp_path: Path,
    preparation: ModuleType,
    hub: ModuleType,
    conversion_lock: dict[str, object],
    use_draft: bool,
) -> None:
    restore_source(tmp_path, "target")
    prepared = tmp_path / "recipes/example/prepared/base"
    build = {"engine": "locked"}
    if use_draft:
        write_conversion(prepared / "converted", conversion_lock, build)

    preparation.prepare_downloads(
        tmp_path, prepared, conversion_lock, build, use_draft=use_draft, approved=()
    )

    assert not (tmp_path / "models/original").exists()
    assert (prepared.parent / "exl3-source/target.json").is_file()


def test_prepare_downloads_verifies_original_draft_when_conversion_is_missing(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType, conversion_lock: dict[str, object]
) -> None:
    restore_source(tmp_path, "target")
    restore_source(tmp_path, "original")
    prepared = tmp_path / "recipes/example/prepared/base"

    preparation.prepare_downloads(tmp_path, prepared, conversion_lock, {}, approved=())

    assert (prepared.parent / "exl3-source/original.json").is_file()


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
    checksum = hashlib.sha256((recipe / "config/models.lock.json").read_bytes()).hexdigest()
    read_object = preparation.exl3_layout.read_object

    def read_lock(path: Path) -> object:
        if path.name == "versions.lock.json":
            return {"engine": "locked"}
        return read_object(path)

    monkeypatch.setattr(preparation.exl3_layout, "read_object", read_lock)
    restore_source(tmp_path / "data", "target")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_models.py",
            "--recipe",
            str(recipe),
            "--models",
            str(tmp_path / "data"),
            "download",
            "--no-draft",
            "--model-lock-sha256",
            checksum,
            "--approved-files",
        ],
    )

    preparation.cli()

    assert not (tmp_path / "data/models/original").exists()
    assert (tmp_path / "data/recipes/recipe/prepared/exl3-source/target.json").is_file()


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
    command += ["--no-draft", "--approved-files", "bundle/model.safetensors"]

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
    assert result.stdout.splitlines()[-4:] == [
        "download",
        "--no-draft",
        "--approved-files",
        "bundle/model.safetensors",
    ]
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
    prepared = tmp_path / "recipes/example/prepared/base"
    unknown = prepared / location
    unknown.mkdir(parents=True)
    (unknown / "keep").write_bytes(PAYLOAD)
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion started"))

    with pytest.raises(ValueError, match=message):
        preparation.quantize(tmp_path, prepared, conversion_lock, {"engine": "locked"})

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

    prepared = tmp_path / "recipes/example/prepared/base"
    build = {"engine": "locked"}
    preparation.quantize(tmp_path, prepared, conversion_lock, build)
    weight = prepared / "converted" / ARTIFACT
    donor = tmp_path / "donor.safetensors"
    os.link(weight, donor)
    modified = weight.stat()
    weight.write_bytes(b"x" * len(PAYLOAD))
    os.utime(weight, ns=(modified.st_atime_ns, modified.st_mtime_ns))
    receipt = (prepared / "converted/prepared.json").read_bytes()
    monkeypatch.setattr(converter, "main", lambda *args: pytest.fail("Conversion started"))

    with pytest.raises(ValueError, match="checksum"):
        preparation.quantize(tmp_path, prepared, conversion_lock, build)

    assert weight.samefile(donor)
    assert weight.read_bytes() == b"x" * len(PAYLOAD)
    assert (prepared / "converted/prepared.json").read_bytes() == receipt


def test_local_upgrade_publishes_staged_conversion_without_intermediate_directories(
    tmp_path: Path,
    preparation: ModuleType,
    converter: ModuleType,
    conversion_lock: dict[str, object],
) -> None:
    output = tmp_path / "recipes/example/prepared/v1.0.0"

    preparation.prepare_local(tmp_path, output, "base", conversion_lock, {"engine": "locked"})

    assert sorted(path.name for path in output.iterdir()) == ["converted"]
    assert (output / "converted" / ARTIFACT).read_bytes() == PAYLOAD
    assert not list(output.glob(".*.partial"))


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
    content = b"{}\n"
    (recipe / "config/models.lock.json").write_bytes(content)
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
            "--approved-files",
            "bundle/model.safetensors",
        ],
    )

    with pytest.raises(SystemExit) as result:
        preparation.cli()

    assert result.value.code == 0
    assert len(commands) == 1
    assert image in commands[0]
    assert f"type=bind,src={models},dst=/models,readonly" in commands[0]
    assert f"type=bind,src={models / 'models'},dst=/models/models" in commands[0]
    command = commands[0]
    assert command[-3:] == ["--approved-files", "bundle/model.safetensors", "--no-draft"]
    assert command[command.index("--model-lock-sha256") + 1] == hashlib.sha256(content).hexdigest()
    assert models.is_dir()


def test_prepare_downloads_verifies_restored_source_offline_for_two_recipes(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType
) -> None:
    spec, files = locked_source("shared-model"), SOURCE_FILES
    bundle = tmp_path / "models/shared-model"
    bundle.mkdir(parents=True)
    for name, content in files.items():
        (bundle / name).write_bytes(content)
    first = tmp_path / "recipes/first/prepared/base"
    second = tmp_path / "recipes/second/prepared/base"

    for prepared in (first, second):
        preparation.prepare_downloads(
            tmp_path, prepared, {"target": spec}, {}, use_draft=False, approved=()
        )

    assert {file.name: file.read_bytes() for file in bundle.iterdir()} == files
    for prepared in (first, second):
        assert (prepared.parent / "exl3-source/shared-model.json").is_file()


def test_prepare_downloads_refuses_conflicting_sidecar_before_fetching_missing_weights(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType
) -> None:
    spec, files = locked_source("shared-model"), SOURCE_FILES
    bundle = tmp_path / "models/shared-model"
    bundle.mkdir(parents=True)
    (bundle / "config.json").write_bytes(files["config.json"])
    (bundle / "tokenizer.json").write_bytes(b"!" * len(files["tokenizer.json"]))
    prepared = tmp_path / "recipes/example/prepared/base"

    with pytest.raises(ValueError, match=r"Checksum mismatch.*tokenizer\.json"):
        preparation.prepare_downloads(
            tmp_path, prepared, {"target": spec}, {}, use_draft=False, approved=()
        )

    assert not (bundle / ARTIFACT).exists()
    assert (bundle / "tokenizer.json").read_bytes() == b"!" * len(files["tokenizer.json"])
    assert not (prepared.parent / "exl3-source/shared-model.json").exists()


def test_prepare_downloads_keeps_conflict_when_a_destination_appears_during_staging(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType
) -> None:
    spec = locked_source("target")
    present = {name: blob for name, blob in SOURCE_FILES.items() if name != ARTIFACT}
    bundle = restore_source(tmp_path, "target", present)
    prepared = tmp_path / "recipes/example/prepared/base"

    def fetch(_repo: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert revision == spec["revision"]
        (bundle / filename).write_bytes(b"conflict")
        stage = local_dir / filename
        stage.write_bytes(PAYLOAD)
        return str(stage)

    hub.__dict__["hf_hub_download"] = fetch

    with pytest.raises(FileExistsError):
        preparation.prepare_downloads(
            tmp_path,
            prepared,
            {"target": spec},
            {},
            use_draft=False,
            approved=(f"target/{ARTIFACT}",),
        )

    assert (bundle / ARTIFACT).read_bytes() == b"conflict"
    assert not (prepared.parent / "exl3-source/target.json").exists()


def test_prepare_downloads_refuses_staged_file_edited_during_second_fetch(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType
) -> None:
    spec = locked_source("target")
    bundle = restore_source(tmp_path, "target", {"tokenizer.json": SOURCE_FILES["tokenizer.json"]})
    prepared = tmp_path / "recipes/example/prepared/base"

    def fetch(_repo: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert revision == spec["revision"]
        if filename == ARTIFACT:
            (local_dir / "config.json").write_bytes(b"!!")
        path = local_dir / filename
        path.write_bytes(SOURCE_FILES[filename])
        return str(path)

    hub.__dict__["hf_hub_download"] = fetch

    with pytest.raises(ValueError, match=r"Checksum mismatch.*config\.json"):
        preparation.prepare_downloads(
            tmp_path,
            prepared,
            {"target": spec},
            {},
            use_draft=False,
            approved=("target/config.json", f"target/{ARTIFACT}"),
        )

    assert sorted(path.name for path in bundle.iterdir()) == ["tokenizer.json"]
    assert not (prepared.parent / "exl3-source/target.json").exists()


@pytest.mark.parametrize("approved", [(), (f"target/{ARTIFACT}",)])
def test_cli_host_download_constrains_hub_calls_to_explicit_approval(
    tmp_path: Path,
    preparation: ModuleType,
    hub: ModuleType,
    approved: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable

    spec = locked_source("target")
    recipe = tmp_path / "recipe"
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/launch.json").write_text('{"runtime":"exllamav3-tabbyapi"}')
    (recipe / "config/models.lock.json").write_text(json.dumps({"target": spec}))
    data = tmp_path / "data"
    bundle = restore_source(
        data,
        "target",
        {name: content for name, content in SOURCE_FILES.items() if name != ARTIFACT},
    )
    read_object = preparation.exl3_layout.read_object
    calls: list[str] = []

    def read_fixture(path: Path) -> object:
        if path.name == "versions.lock.json":
            return {"image": "locked:test"}
        return read_object(path)

    def fetch(_repo: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert revision == spec["revision"]
        calls.append(filename)
        path = local_dir / filename
        path.write_bytes(SOURCE_FILES[filename])
        return str(path)

    def run_container(root: Path, recipe_name: str, build: Callable[[str], list[str]]) -> int:
        assert (root, recipe_name) == (data, recipe.name)
        command = build("test-operation")
        action = command[command.index("download") :]
        with monkeypatch.context() as container:
            container.setattr(
                sys,
                "argv",
                ["prepare_models.py", "--recipe", str(recipe), "--models", str(data), *action],
            )
            try:
                preparation.cli()
            except SystemExit as error:
                if not isinstance(error.code, int):
                    raise
                return error.code
        return 0

    hub.__dict__["hf_hub_download"] = fetch
    monkeypatch.setattr(preparation.exl3_layout, "read_object", read_fixture)
    monkeypatch.setattr("writer_intents.run_direct_writer", run_container)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_models.py",
            "--host",
            "--recipe",
            str(recipe),
            "--models",
            str(data),
            "download",
            "--no-draft",
            "--approved-files",
            *approved,
        ],
    )

    with pytest.raises(SystemExit) as result:
        preparation.cli()

    assert result.value.code == (0 if approved else 1)
    assert calls == ([ARTIFACT] if approved else [])
    assert (bundle / ARTIFACT).is_file() == bool(approved)


def test_cli_download_rejects_same_path_model_lock_drift_before_hub_call(
    tmp_path: Path,
    preparation: ModuleType,
    hub: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    recipe = tmp_path / "recipe"
    config = recipe / "config"
    config.mkdir(parents=True)
    (config / "launch.json").write_text('{"runtime":"exllamav3-tabbyapi"}')
    pinned = locked_source("target")
    digest = hashlib.sha256(json.dumps({"target": pinned}).encode()).hexdigest()
    (config / "models.lock.json").write_text(
        json.dumps({"target": {**pinned, "revision": "b" * 40}})
    )
    models = tmp_path / "data"
    read_object = preparation.exl3_layout.read_object
    monkeypatch.setattr(
        preparation.exl3_layout,
        "read_object",
        lambda path: {} if path.name == "versions.lock.json" else read_object(path),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prepare_models.py",
            "--recipe",
            str(recipe),
            "--models",
            str(models),
            "download",
            "--no-draft",
            "--model-lock-sha256",
            digest,
            "--approved-files",
            *(f"target/{name}" for name in SOURCE_FILES),
        ],
    )

    with pytest.raises(SystemExit) as result:
        preparation.cli()

    assert result.value.code == 1
    assert "EXL3 model lock changed after approval" in capsys.readouterr().err
    assert not models.exists()


def test_prepare_downloads_refuses_same_inode_edit_at_rename_boundary(
    tmp_path: Path, preparation: ModuleType, hub: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    spec = locked_source("target")
    present = {name: blob for name, blob in SOURCE_FILES.items() if name != ARTIFACT}
    bundle = restore_source(tmp_path, "target", present)
    prepared = tmp_path / "recipes/example/prepared/base"
    final = bundle / ARTIFACT
    rename = preparation.rename_without_replacement

    def fetch(_repo: str, filename: str, *, revision: str, local_dir: Path) -> str:
        assert revision == spec["revision"]
        staged = local_dir / filename
        staged.write_bytes(PAYLOAD)
        return str(staged)

    def rename_and_edit(directory: int, source: str, destination: str) -> None:
        rename(directory, source, destination)
        info = final.stat()
        final.write_bytes(b"!" * len(PAYLOAD))
        os.utime(final, ns=(info.st_atime_ns, info.st_mtime_ns))

    hub.__dict__["hf_hub_download"] = fetch
    monkeypatch.setattr(preparation, "rename_without_replacement", rename_and_edit)

    with pytest.raises(ValueError, match=r"Checksum mismatch.*model\.safetensors"):
        preparation.prepare_downloads(
            tmp_path,
            prepared,
            {"target": spec},
            {},
            use_draft=False,
            approved=(f"target/{ARTIFACT}",),
        )

    assert not (prepared.parent / "exl3-source/target.json").exists()
    assert final.read_bytes() == b"!" * len(PAYLOAD)
