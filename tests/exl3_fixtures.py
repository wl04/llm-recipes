"""Small, deterministic EXL3 source-lock and conversion fixtures."""

import hashlib
import json
from pathlib import Path
from typing import Any

from model_artifacts import inventory

ARTIFACT = "model.safetensors"
PAYLOAD = b"tiny model fixture"
SOURCE_FILES = {"config.json": b"{}", ARTIFACT: PAYLOAD, "tokenizer.json": b'{"vocab":{}}'}


def locked_source(directory: str, files: dict[str, bytes] | None = None) -> dict[str, Any]:
    files = SOURCE_FILES if files is None else files
    return {
        "repo_id": "example/model",
        "revision": "a" * 40,
        "directory": directory,
        "files": list(files),
        "inventory": {
            name: {
                "size_bytes": len(content),
                **(
                    {"sha256": hashlib.sha256(content).hexdigest()}
                    if name.endswith(".safetensors")
                    else {
                        "git_blob_sha1": hashlib.sha1(
                            f"blob {len(content)}\0".encode() + content
                        ).hexdigest()
                    }
                ),
            }
            for name, content in files.items()
        },
    }


def restore_source(data: Path, directory: str, files: dict[str, bytes] | None = None) -> Path:
    folder = data / "models" / directory
    folder.mkdir(parents=True)
    for name, content in (SOURCE_FILES if files is None else files).items():
        (folder / name).write_bytes(content)
    return folder


def write_conversion(folder: Path, lock: dict[str, Any], build: dict[str, str]) -> None:
    folder.mkdir(parents=True)
    (folder / "config.json").write_text("{}")
    (folder / ARTIFACT).write_bytes(PAYLOAD)
    records = inventory(folder)
    (folder / "prepared.json").write_text(
        json.dumps(
            {
                "source": lock["draft"],
                "target": lock["target"],
                "build": build,
                "arguments": lock["conversion"]["arguments"],
                "inventory": records,
                "sha256": {name: record["sha256"] for name, record in records.items()},
            }
        )
    )
