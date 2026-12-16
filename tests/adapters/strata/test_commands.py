import hashlib
import json
import runpy
import subprocess
from pathlib import Path
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/strata"


@pytest.fixture
def commands() -> dict[str, Any]:
    return runpy.run_path(str(SOURCE / "commands.py"))


def test_convert_passes_first_shard_and_bf16_flag_for_split_pack(
    tmp_path: Path, commands: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    for i in (3, 1, 2):
        (model / f"model-{i:05}-of-00003.gguf").write_bytes(b"GGUF")
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, check: calls.append(argv))

    commands["convert"](model, output, ["pack", "bf16"])

    assert len(calls) == 1
    assert calls[0][1:] == [
        "/opt/src/strata/tools/iq_pack.py",
        "--gguf",
        str(model / "model-00001-of-00003.gguf"),
        "--out",
        str(output / "pack"),
        "--compat-bf16",
    ]


def test_config_binds_original_shards_features_and_served_id(
    tmp_path: Path, commands: dict[str, Any]
) -> None:
    for name in ("a-00001-of-00002.gguf", "a-00002-of-00002.gguf", "projector.gguf"):
        (tmp_path / name).write_bytes(b"GGUF")

    config = commands["config"](tmp_path, ["8192", "vision", "mtp", "my-model"])

    assert config["model_name"] == "my-model"
    assert config["port"] == 8000
    assert config["vision"]["gpu"] is False
    assert config["drafting"] == "mtp"
    args = config["args"]
    assert args[args.index("--ple-gguf") + 1].endswith("00002-of-00002.gguf")
    assert args[args.index("--native") + 1].endswith("00001-of-00002.gguf")
    assert args[args.index("--max-context") + 1] == "8192"


def test_config_excludes_optional_assets_for_text(tmp_path: Path, commands: dict[str, Any]) -> None:
    (tmp_path / "one.gguf").write_bytes(b"GGUF")

    config = commands["config"](tmp_path, ["4096", "text", "plain", "local"])

    assert config["drafting"] == "off"
    assert "vision" not in config
    assert "--vision" not in config["args"]
    assert "--mtp" not in config["args"]


@pytest.mark.parametrize(
    "tokens", [["1025", "text", "plain", "local"], ["4096", "text", "plain", "--exec"]]
)
def test_config_refuses_unreviewed_values(
    tmp_path: Path, commands: dict[str, Any], tokens: list[str]
) -> None:
    (tmp_path / "one.gguf").write_bytes(b"GGUF")

    with pytest.raises(ValueError, match="settings"):
        commands["config"](tmp_path, tokens)


def test_mtp_source_rejects_changed_payload_against_image_pins(
    tmp_path: Path, commands: dict[str, Any]
) -> None:
    tool = tmp_path / "mtp_fetch.py"
    name = "mtp.test"
    digest = hashlib.sha256(b"ok").hexdigest()
    revision = "de4b8e4d43b917e7706784d8bb445c9af86a3540"
    tool.write_text(
        f"PINNED_REVISION = '{revision}'\nSHA256 = {{'{name}': '{digest}'}}\nraise Exception()"
    )
    row = {"name": name, "shape": [1], "dtype": "BF16", "file": "tensors/mtp.test.bin"}
    (tmp_path / "mtp-manifest.json").write_text(json.dumps([{**row, "sha256": digest}]))
    (tmp_path / "mtp-inventory.json").write_text(
        json.dumps({"repo": f"https://huggingface.co/Qwen/Qwen3.8-Flash-Next/resolve/{revision}/"})
    )
    payload = tmp_path / "mtp.test.bin"
    payload.write_bytes(b"ok")

    commands["mtp_source"](tmp_path, tmp_path / "stage", tool)
    assert (tmp_path / "stage/tensors/mtp.test.bin").read_bytes() == b"ok"
    payload.write_bytes(b"no")
    with pytest.raises(ValueError, match="checksum"):
        commands["mtp_source"](tmp_path, tmp_path / "changed", tool)


def test_extract_refuses_unverified_archive_before_opening_tar(tmp_path: Path) -> None:
    source = tmp_path / "archive"
    source.write_bytes(b"not a tar")
    fetch = runpy.run_path(str(SOURCE / "fetch_sources.py"))

    with pytest.raises(ValueError, match="checksum"):
        fetch["extract_verified"](source, tmp_path / "dest", "a" * 64)
