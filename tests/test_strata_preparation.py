"""Preparation integrity and interrupted-download handling without model downloads."""

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from test_strata import RUNTIME, UNSLOTH, load_module

prepare = load_module("strata_prepare", RUNTIME / "scripts/prepare_models.py")


def test_download_reuses_verified_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.write_bytes(b"weights")
    digest = hashlib.sha256(b"weights").hexdigest()

    with patch.object(prepare.urllib.request, "urlopen") as request:
        prepare.download("https://example.invalid/model", path, 7, digest)

    request.assert_not_called()


def test_download_rejects_corrupt_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.write_bytes(b"damaged")

    with pytest.raises(ValueError, match="checksum"):
        prepare.download("https://example.invalid/model", path, 7, "0" * 64)

    assert path.read_bytes() == b"damaged"


def test_download_publishes_verified_partial_without_network(tmp_path: Path) -> None:
    path = tmp_path / "model"
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(b"weights")

    with patch.object(prepare.urllib.request, "urlopen") as request:
        prepare.download(
            "https://example.invalid/model", path, 7, hashlib.sha256(b"weights").hexdigest()
        )

    request.assert_not_called()
    assert path.read_bytes() == b"weights"
    assert not partial.exists()


def test_download_rejects_ignored_resume_range(tmp_path: Path) -> None:
    path = tmp_path / "model"
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(b"wei")

    with patch.object(prepare.urllib.request, "urlopen") as request:
        request.return_value.__enter__.return_value.status = 200
        with pytest.raises(ValueError, match="resume range"):
            prepare.download("https://example.invalid/model", path, 7, "0" * 64)

    assert partial.read_bytes() == b"wei"
    assert not path.exists()


def test_download_resumes_and_verifies_response(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.with_name(path.name + ".part").write_bytes(b"wei")

    with patch.object(prepare.urllib.request, "urlopen") as request:
        response = request.return_value.__enter__.return_value
        response.status = 206
        response.headers = {"Content-Range": "bytes 3-6/7"}
        response.read.side_effect = [b"ghts", b""]
        prepare.download(
            "https://example.invalid/model", path, 7, hashlib.sha256(b"weights").hexdigest()
        )

    assert path.read_bytes() == b"weights"


def test_pack_command_selects_four_shards_and_compatibility_for_unsloth() -> None:
    lock = {
        "files": [{"path": "UD-IQ3_XXS/model-00001-of-00004.gguf"}],
        "pack": {"compat_bf16": True},
    }
    args = prepare.pack_arguments(lock, Path("/models/strata-unsloth"))
    assert args == [
        "--gguf",
        "/models/strata-unsloth/models/UD-IQ3_XXS/model-00001-of-00004.gguf",
        "--out",
        "/models/strata-unsloth/packs/iq3_xxs",
        "--compat-bf16",
    ]


def test_pack_command_preserves_two_shard_ista_defaults() -> None:
    lock = {"files": [{"path": "IQ3_XXS/model-00001-of-00002.gguf"}]}
    args = prepare.pack_arguments(lock, Path("/models/strata"))
    assert args[1] == "/models/strata/models/IQ3_XXS/model-00001-of-00002.gguf"
    assert "--compat-bf16" not in args


@pytest.mark.parametrize("optional", [False, True])
@pytest.mark.parametrize("versioned", [False, True])
def test_prepare_records_selected_lock_without_touching_baseline(
    tmp_path: Path, versioned: bool, optional: bool
) -> None:
    import json
    import subprocess

    root = tmp_path / "recipes/strata-unsloth"
    baseline = tmp_path / "strata/prepared.json"
    baseline.parent.mkdir()
    baseline.write_text("baseline receipt")
    lock = json.loads((UNSLOTH / "config/models.lock.json").read_text())
    versions = json.loads((RUNTIME / "container/versions.lock.json").read_text())
    recipe = tmp_path / "recipe"
    config = recipe / "config"
    config.mkdir(parents=True)
    selected = "strata/releases/v0.2.18" if versioned else "strata"
    (config / "launch.json").write_text(json.dumps({"runtime": selected}))
    for item in lock["files"]:
        item["size_bytes"] = len(b"fixture")
        item["sha256"] = hashlib.sha256(b"fixture").hexdigest()
    (config / "models.lock.json").write_text(json.dumps(lock))
    runtime = tmp_path / "runtimes/strata"
    lock_path = tmp_path / "runtimes" / selected / "container/versions.lock.json"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(json.dumps(versions))
    original_read = Path.read_text
    calls: list[list[str]] = []
    urls: list[str] = []

    def read(path: Path) -> str:
        if path == Path("/opt/build/versions.lock.json"):
            return json.dumps(versions)
        return original_read(path)

    def download(url: str, path: Path, size: int, digest: str, data_root: Path) -> None:
        if not path.exists():
            urls.append(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if Path(command[1]).name == "iq_pack.py":
            folder = Path(command[command.index("--out") + 1])
            outputs = [
                "native_experts.txt",
                "index.txt",
                "dense.bin",
                "tokenizer/vocab.json",
                "tokenizer/tokenizer.json",
                "tokenizer/chat_template.jinja",
            ]
        elif Path(command[1]).name == "mtp_rt.py":
            folder = Path(command[command.index("--out") + 1])
            outputs = ["experts.bin", "dense.bin", "dense.txt"]
        else:
            return subprocess.CompletedProcess(command, 0)
        for name in outputs:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        return subprocess.CompletedProcess(command, 0)

    def copy(source: Path, destination: Path) -> None:
        destination.write_bytes(b"vocabulary")

    with (
        patch.object(Path, "read_text", read),
        patch.object(prepare, "RUNTIME", runtime),
        patch.object(prepare, "shared_source", return_value=tmp_path / "shared-source"),
        patch.object(prepare, "tensor_hashes", return_value={}),
        patch.object(prepare, "pinned_mtp_revision", return_value=lock["mtp"]["revision"]),
        patch.object(prepare, "download", download),
        patch.object(prepare, "prepare_projector") as projector,
        patch.object(prepare.subprocess, "run", run),
        patch.object(prepare.shutil, "copyfile", copy),
    ):
        prepare.prepare(recipe, root, use_draft=optional, use_vision=optional)
        if versioned:
            with patch.object(prepare.subprocess, "run") as rerun:
                prepare.prepare(recipe, root, use_draft=optional, use_vision=optional)
            rerun.assert_not_called()

    projector_lock = lock.pop("projector")
    output = root / "prepared/v0.2.18" if versioned else root
    assert json.loads((output / "prepared.json").read_text()) == {"models": lock, "image": versions}
    assert baseline.read_text() == "baseline receipt"
    source = lock["files"][-1]["path"]
    assert not (root / "models" / source).exists()
    if optional:
        projector.assert_called_with(projector_lock, root.parents[1])
        pack_mtp = next(command for command in calls if Path(command[1]).name == "mtp_pack.py")
        assert pack_mtp[pack_mtp.index("--src") + 1] == str(tmp_path / "shared-source")
        assert (tmp_path / "projectors" / source).is_file()
        assert len(urls) == 5
        assert "ISTA-DASLab/" in urls[-1]
    else:
        projector.assert_not_called()
        assert not (output / "mtp").exists()
        assert not (tmp_path / "projectors" / source).exists()
        assert len(calls) == 1
        assert len(urls) == 4
    assert all("unsloth/Qwen3.8-Flash-Next-GGUF/resolve/084c631" in url for url in urls[:4])
    assert "--compat-bf16" in calls[0]
    assert "00001-of-00004.gguf" in calls[0][3]


@pytest.mark.parametrize("override", [False, True])
def test_prepare_host_mounts_runtime_and_selected_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    import subprocess
    import sys

    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "default"))
    models = tmp_path / ("models" if override else "default")
    argv = ["prepare_models.py", "--recipe", str(UNSLOTH)]
    if override:
        argv.extend(["--models", str(models)])
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[2:4] == ["context", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "unix:///tmp/engine.sock\n")
        if "info" in command:
            return subprocess.CompletedProcess(command, 0, "local-engine\n")
        if command[4] == "create":
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "c" * 64)
        assert command[4:7] == ["container", "start", "--attach"]
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("writer_intents.subprocess.run", run)
    monkeypatch.setattr("writer_intents.retire_preparation_container", lambda *a, **kw: None)

    with patch.object(sys, "argv", argv):
        assert prepare.main() == 0

    (command,) = calls
    assert f"type=bind,src={models},dst=/models" in command
    assert f"type=bind,src={UNSLOTH},dst=/recipes/{UNSLOTH.name},readonly" in command
    assert f"type=bind,src={RUNTIME},dst=/runtime,readonly" in command
    assert command[-4:] == [
        "/runtime/scripts/prepare_models.py",
        "--recipe",
        f"/recipes/{UNSLOTH.name}",
        "--inside-container",
    ]


def test_release_preparation_uses_shared_weights_and_versioned_outputs(tmp_path: Path) -> None:
    args = prepare.pack_arguments(
        {
            "files": [
                {
                    "path": "weights-00001-of-00002.gguf",
                }
            ]
        },
        tmp_path,
        tmp_path / "prepared/v0.2.18",
    )
    assert args[1] == str(tmp_path / "models/weights-00001-of-00002.gguf")
    assert args[3] == str(tmp_path / "prepared/v0.2.18/packs/iq3_xxs")


def test_shared_projector_is_converted_once_and_checked_on_reuse(tmp_path: Path) -> None:
    source = tmp_path / "projectors" / "bf16.gguf"
    source.parent.mkdir()
    source.write_bytes(b"source")
    target = tmp_path / "projectors/q8.gguf"
    projector = {
        "path": "projectors/q8.gguf",
        "source": source.name,
        "size_bytes": 2,
        "sha256": hashlib.sha256(b"q8").hexdigest(),
    }

    def convert(original: Path, partial: Path) -> None:
        assert original == source
        partial.write_bytes(b"q8")

    with patch.object(prepare, "quantize_projector", side_effect=convert) as run:
        prepare.prepare_projector(projector, tmp_path)
        prepare.prepare_projector(projector, tmp_path)
        target.write_bytes(b"xx")
        with pytest.raises(ValueError, match="checksum"):
            prepare.prepare_projector(projector, tmp_path)
    run.assert_called_once()


@pytest.mark.parametrize("matches", [True, False])
def test_prepare_weights_reuses_only_verified_sibling_shards(tmp_path: Path, matches: bool) -> None:
    root = tmp_path / "recipes/new"
    sibling = tmp_path / "recipes/old/models/quant/old-00004.gguf"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(b"weights" if matches else b"dAMaged")
    filename = "other/new-00004.gguf"
    item = {
        "path": filename,
        "size_bytes": 7,
        "sha256": hashlib.sha256(b"weights").hexdigest(),
    }
    lock = {"repository": "test/weights", "revision": "rev", "files": [item]}
    target = root / "models" / filename
    with patch.object(prepare.urllib.request, "urlopen") as request:
        request.return_value.__enter__.return_value.read.side_effect = [b"weights", b""]
        prepare.prepare_weights(root, lock, None)
        assert request.call_count == (0 if matches else 1)
    assert target.read_bytes() == b"weights"
    assert target.samefile(sibling) == matches
    assert sibling.read_bytes() == (b"weights" if matches else b"dAMaged")


def test_iq4_recipe_uses_its_own_pack_directory() -> None:
    import json

    recipe = UNSLOTH.with_name("strata-qwen3.8-flash-next-unsloth-ud-iq4-xs")
    lock = json.loads((recipe / "config/models.lock.json").read_text())
    args = prepare.pack_arguments(lock, Path("/models/new"))
    assert args[3] == "/models/new/packs/iq4_xs"
    assert "--compat-bf16" in args
