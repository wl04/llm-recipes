"""Preparation integrity and interrupted-download handling without model downloads."""

import hashlib
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest
import strata_downloads
from test_strata import RUNTIME, UNSLOTH, load_module

prepare = load_module("strata_prepare", RUNTIME / "scripts/prepare_models.py")


def test_prepare_weights_uses_one_source_bundle_for_two_recipes(tmp_path: Path) -> None:
    filename = "UD-IQ4_XS/model-00001-of-00001.gguf"
    payload = b"test shard"
    lock = {
        "model_id": "qwen-unsloth-iq4-xs",
        "repository": "example/qwen",
        "revision": "test",
        "files": [
            {
                "path": filename,
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        ],
    }
    source = tmp_path / "models" / "qwen-unsloth-iq4-xs" / filename
    source.parent.mkdir(parents=True)
    source.write_bytes(payload)

    with patch.object(
        urllib.request, "urlopen", side_effect=AssertionError("unexpected download")
    ) as request:
        prepare.prepare_weights(tmp_path / "recipes/one", lock, None)
        prepare.prepare_weights(tmp_path / "recipes/two", lock, None)

    request.assert_not_called()
    assert source.read_bytes() == payload
    assert not (tmp_path / "recipes").exists()


def test_download_reuses_verified_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.write_bytes(b"weights")
    digest = hashlib.sha256(b"weights").hexdigest()

    with patch.object(urllib.request, "urlopen") as request:
        strata_downloads.download("https://example.invalid/model", path, 7, digest)

    request.assert_not_called()


def test_download_rejects_corrupt_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.write_bytes(b"damaged")

    with pytest.raises(ValueError, match="checksum"):
        strata_downloads.download("https://example.invalid/model", path, 7, "0" * 64)

    assert path.read_bytes() == b"damaged"


def test_download_publishes_verified_partial_without_network(tmp_path: Path) -> None:
    path = tmp_path / "model"
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(b"weights")

    with patch.object(urllib.request, "urlopen") as request:
        strata_downloads.download(
            "https://example.invalid/model", path, 7, hashlib.sha256(b"weights").hexdigest()
        )

    request.assert_not_called()
    assert path.read_bytes() == b"weights"
    assert not partial.exists()


def test_download_rejects_ignored_resume_range(tmp_path: Path) -> None:
    path = tmp_path / "model"
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(b"wei")

    with patch.object(urllib.request, "urlopen") as request:
        request.return_value.__enter__.return_value.status = 200
        with pytest.raises(ValueError, match="resume range"):
            strata_downloads.download("https://example.invalid/model", path, 7, "0" * 64)

    assert partial.read_bytes() == b"wei"
    assert not path.exists()


def test_download_resumes_and_verifies_response(tmp_path: Path) -> None:
    path = tmp_path / "model"
    path.with_name(path.name + ".part").write_bytes(b"wei")

    with patch.object(urllib.request, "urlopen") as request:
        response = request.return_value.__enter__.return_value
        response.status = 206
        response.headers = {"Content-Range": "bytes 3-6/7"}
        response.read.side_effect = [b"ghts", b""]
        strata_downloads.download(
            "https://example.invalid/model", path, 7, hashlib.sha256(b"weights").hexdigest()
        )

    assert path.read_bytes() == b"weights"


def test_download_preserves_conflicting_file_created_during_fetch(tmp_path: Path) -> None:
    path = tmp_path / "model"
    digest = hashlib.sha256(b"weights").hexdigest()

    chunks = iter([b"weights", b""])

    def read(size: int) -> bytes:
        path.write_bytes(b"damaged")
        return next(chunks)

    with patch.object(urllib.request, "urlopen") as request:
        request.return_value.__enter__.return_value.read.side_effect = read
        with pytest.raises(ValueError, match="checksum"):
            strata_downloads.download("https://example.invalid/model", path, 7, digest)

    assert path.read_bytes() == b"damaged"
    assert path.with_suffix(".part").read_bytes() == b"weights"


def test_pack_command_selects_four_shards_and_compatibility_for_unsloth() -> None:
    lock = {
        "model_id": "qwen-unsloth",
        "files": [{"path": "UD-IQ3_XXS/model-00001-of-00004.gguf"}],
        "pack": {"compat_bf16": True},
    }
    args = prepare.pack_arguments(lock, Path("/models/recipes/strata-unsloth"))
    assert args == [
        "--gguf",
        "/models/models/qwen-unsloth/UD-IQ3_XXS/model-00001-of-00004.gguf",
        "--out",
        "/models/recipes/strata-unsloth/prepared/base/packs/iq3_xxs",
        "--compat-bf16",
    ]


def test_pack_command_preserves_two_shard_ista_defaults() -> None:
    lock = {"model_id": "qwen-ista", "files": [{"path": "IQ3_XXS/model-00001-of-00002.gguf"}]}
    args = prepare.pack_arguments(lock, Path("/models/recipes/strata"))
    assert args[1] == "/models/models/qwen-ista/IQ3_XXS/model-00001-of-00002.gguf"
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
    stage = root / "prepared" / (".v0.2.18.partial" if versioned else ".base.partial")
    stage.mkdir(parents=True)
    model_inputs = {name: value for name, value in lock.items() if name != "projector"}
    (stage / "preparing.json").write_text(json.dumps({"models": model_inputs, "image": versions}))
    (stage / "prepared.tmp").symlink_to(baseline)
    original_read = Path.read_text
    calls: list[list[str]] = []
    urls: list[str] = []

    def read(path: Path) -> str:
        if path == Path("/opt/build/versions.lock.json"):
            return json.dumps(versions)
        return original_read(path)

    def download(
        url: str, path: Path, size: int, digest: str, *, allow_download: bool = True
    ) -> None:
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
        patch.object(strata_downloads, "download", download),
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
    output = root / "prepared/v0.2.18" if versioned else root / "prepared/base"
    assert json.loads((output / "prepared.json").read_text()) == {"models": lock, "image": versions}
    assert baseline.read_text() == "baseline receipt"
    assert not (output / "prepared.tmp").is_symlink()
    source = lock["files"][-1]["path"]
    assert not (root / "models" / source).exists()
    if optional:
        projector.assert_called_with(projector_lock, root)
        pack_mtp = next(command for command in calls if Path(command[1]).name == "mtp_pack.py")
        assert pack_mtp[pack_mtp.index("--src") + 1] == str(tmp_path / "shared-source")
        assert (tmp_path / "models" / projector_lock["model_id"] / source).is_file()
        assert len(urls) == 5
        assert "ISTA-DASLab/" in urls[-1]
    else:
        projector.assert_not_called()
        assert not (output / "mtp").exists()
        assert not (tmp_path / "models" / projector_lock["model_id"] / source).exists()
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
    assert f"type=bind,src={models},dst=/models,readonly" in command
    assert f"type=bind,src={UNSLOTH},dst=/recipes/{UNSLOTH.name},readonly" in command
    assert f"type=bind,src={RUNTIME},dst=/runtime,readonly" in command
    assert command[-6:] == [
        "/runtime/scripts/prepare_models.py",
        "--recipe",
        f"/recipes/{UNSLOTH.name}",
        "--inside-container",
        "--model-lock-sha256",
        hashlib.sha256((UNSLOTH / "config/models.lock.json").read_bytes()).hexdigest(),
    ]


def test_release_preparation_uses_shared_weights_and_versioned_outputs(tmp_path: Path) -> None:
    root = tmp_path / "recipes/test"
    args = prepare.pack_arguments(
        {
            "model_id": "qwen-test",
            "files": [{"path": "weights-00001-of-00002.gguf"}],
        },
        root,
        root / "prepared/v0.2.18",
    )
    assert args[1] == str(tmp_path / "models/qwen-test/weights-00001-of-00002.gguf")
    assert args[3] == str(root / "prepared/v0.2.18/packs/iq3_xxs")


def test_prepare_projector_checks_existing_recipe_output_before_reuse(tmp_path: Path) -> None:
    root = tmp_path / "recipes/test"
    source = tmp_path / "models/test-projector/bf16.gguf"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    target = root / "prepared/projectors/q8.gguf"
    projector = {
        "model_id": "test-projector",
        "path": "projectors/q8.gguf",
        "source": source.name,
        "size_bytes": 2,
        "sha256": hashlib.sha256(b"q8").hexdigest(),
    }

    def convert(original: Path, partial: Path) -> None:
        assert original == source
        partial.write_bytes(b"q8")

    with patch.object(prepare, "quantize_projector", side_effect=convert) as run:
        prepare.prepare_projector(projector, root)
        prepare.prepare_projector(projector, root)
        target.write_bytes(b"xx")
        with pytest.raises(ValueError, match="checksum"):
            prepare.prepare_projector(projector, root)
    run.assert_called_once()


def test_prepare_refuses_changed_lock_before_publishing_any_source(tmp_path: Path) -> None:
    root = tmp_path / "recipes/test"

    with pytest.raises(ValueError, match="Model lock changed after preview"):
        prepare.prepare(UNSLOTH, root, model_lock_sha256="0" * 64)

    assert not root.exists()
    assert not (tmp_path / "models").exists()


def test_prepare_weights_refuses_to_fetch_file_absent_after_preview(tmp_path: Path) -> None:
    lock = {
        "model_id": "test-model",
        "repository": "test/weights",
        "revision": "rev",
        "files": [{"path": "new.gguf", "size_bytes": 7, "sha256": "0" * 64}],
    }
    root = tmp_path / "recipes/test"
    with (
        patch.object(urllib.request, "urlopen") as fetch,
        pytest.raises(ValueError, match="preview again"),
    ):
        prepare.prepare_weights(root, lock, None, approved_downloads=frozenset())

    fetch.assert_not_called()
    assert not (tmp_path / "models/test-model/new.gguf").exists()


def test_prepare_mtp_refuses_network_when_cached_source_disappears_after_preview(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recipes/test"
    lock = {"repository": "org/weights", "revision": "a" * 40}
    with (
        patch.object(prepare, "tensor_hashes", return_value={"mtp.weight": "0" * 64}),
        patch.object(prepare, "subprocess") as engine,
        pytest.raises(ValueError, match="preview again"),
    ):
        prepare._prepare_mtp(
            root / "prepared/base/mtp",
            root,
            lock,
            tmp_path,
            engine.run,
            approved_downloads=frozenset(),
        )

    engine.run.assert_not_called()


def test_prepare_weights_ignores_other_bundles_when_locked_source_is_missing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recipes/new"
    other = tmp_path / "models/another-bundle/quant/old-00004.gguf"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"weights")
    filename = "other/new-00004.gguf"
    item = {
        "path": filename,
        "size_bytes": 7,
        "sha256": hashlib.sha256(b"weights").hexdigest(),
    }
    lock = {"model_id": "new", "repository": "test/weights", "revision": "rev", "files": [item]}
    target = tmp_path / "models/new" / filename

    with patch.object(urllib.request, "urlopen") as request:
        request.return_value.__enter__.return_value.read.side_effect = [b"weights", b""]
        prepare.prepare_weights(root, lock, None)

    request.assert_called_once()
    assert target.read_bytes() == b"weights"
    assert not target.samefile(other)
    assert other.read_bytes() == b"weights"


def test_iq4_recipe_uses_its_own_pack_directory() -> None:
    import json

    recipe = UNSLOTH.with_name("strata-qwen3.8-flash-next-unsloth-ud-iq4-xs")
    lock = json.loads((recipe / "config/models.lock.json").read_text())
    args = prepare.pack_arguments(lock, Path("/models/recipes/new"))
    assert args[3] == "/models/recipes/new/prepared/base/packs/iq4_xs"
    assert "--compat-bf16" in args


def test_fetch_strata_source_rejects_destination_replacement_during_download(
    tmp_path: Path,
) -> None:
    from io import BytesIO

    root = tmp_path / "root"
    destination = root / "models"
    destination.mkdir(parents=True)
    payload = b"content"
    source = strata_downloads.StrataDownload(
        destination / "model.gguf",
        "org/repo",
        "a" * 40,
        "model.gguf",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
    )
    info = root.stat()

    def changed(*args: object, **kwargs: object) -> BytesIO:
        destination.rename(root / "old")
        destination.mkdir()
        return BytesIO(payload)

    with (
        patch.object(urllib.request, "urlopen", changed),
        pytest.raises(ValueError, match="destination changed"),
    ):
        strata_downloads.fetch_strata_source(root, source, identity=(info.st_dev, info.st_ino))

    assert list(destination.iterdir()) == []
