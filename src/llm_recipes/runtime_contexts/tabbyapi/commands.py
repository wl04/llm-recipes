"""TabbyAPI and ExLlamaV3 entry points for reviewed read-only model mounts."""

import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import get_args

_TABBY = Path("/opt/src/tabbyAPI")


def inventory(folder: Path) -> tuple[Path, ...]:
    """Check that the host-validated selection arrived with its complete shard map."""
    paths = tuple(folder.iterdir())
    weights = {path.name for path in paths if path.suffix == ".safetensors"}
    if (
        not weights
        or folder / "config.json" not in paths
        or any(not p.is_file() or p.is_symlink() or not p.stat().st_size for p in paths)
    ):
        raise ValueError("Incomplete model mount")
    index = folder / "model.safetensors.index.json"
    if index in paths:
        if index.stat().st_size > 16 << 20:
            raise ValueError("Invalid shard index")
        mapping = json.loads(index.read_bytes())["weight_map"]
        if not isinstance(mapping, dict) or set(mapping.values()) != weights:
            raise ValueError("Missing or unexpected model shards")
    elif len(weights) != 1:
        raise ValueError("Missing shard index")
    return paths


def _link(folder: Path, parent: Path, name: str) -> str:
    # The real directory basename, not a mount path or profile, is the OpenAI model ID.
    target = parent / name
    target.mkdir(parents=True)
    for path in inventory(folder):
        (target / path.name).symlink_to(path)
    return str(parent)


def config(
    runtime: Path, model: Path, draft: Path | None, tokens: list[str]
) -> dict[str, dict[str, object]]:
    family, context, mode, bits, name = tokens
    if (
        family != "tabbyapi"
        or not re.fullmatch(r"[1-9][0-9]{3,5}", context)
        or not 1024 <= int(context) <= 131072
        or int(context) % 256
        or mode != ("plain" if draft is None else "draft")
        or bits not in ("4", "6", "8")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name)
    ):
        raise ValueError("Invalid TabbyAPI settings")
    cache = f"{bits},{bits}"
    drafting: dict[str, object] = {"draft_mode": "disabled"}
    if draft is not None:
        drafting = {
            "draft_mode": "model",
            "draft_model_name": "draft",
            "draft_model_dir": _link(draft, runtime / "drafts", "draft"),
            "draft_cache_mode": cache,
        }
    return {
        "network": {
            "api_servers": ["oai"],
            "host": "0.0.0.0",
            "port": 8000,
            "disable_auth": True,
            "allowed_origins": [],
            "disable_fetch_requests": True,
        },
        "model": {
            "backend": "exllamav3",
            "model_dir": _link(model, runtime / "models", name),
            "model_name": name,
            "max_seq_len": int(context),
            "cache_size": int(context),
            "cache_mode": cache,
            "chunk_size": 1024,
            "max_batch_size": 1,
            "tensor_parallel": False,
            "vision": False,
            "vision_offload": False,
            "inline_model_loading": False,
        },
        "draft_model": drafting,
    }


def _select_device() -> None:
    probe = [sys.executable, "-P", "/opt/build/check_image.py", "--device-info"]
    index = subprocess.check_output(probe, text=True, timeout=120).strip()
    if not re.fullmatch(r"[0-9]+", index):
        raise RuntimeError("Invalid HIP device index")
    os.environ["HIP_VISIBLE_DEVICES"] = index


def start(tokens: list[str]) -> None:
    runtime = Path(tempfile.mkdtemp(dir="/tmp", prefix="tabby-"))
    draft = Path("/draft") if tokens[2:3] == ["draft"] else None
    settings = config(runtime, Path("/model"), draft, tokens)
    for name in ("templates", "sampler_overrides", "loras"):
        (runtime / name).symlink_to(_TABBY / name, target_is_directory=True)
    os.chdir(runtime)
    _select_device()
    schema = importlib.import_module("common.config_models").TabbyConfigModel
    for section, values in settings.items():
        annotation = schema.model_fields[section].annotation
        model = next(t for t in get_args(annotation) if t is not type(None))
        if values.keys() - model.model_fields.keys():
            raise ValueError("Unexpected TabbyAPI configuration fields")
    schema.model_validate(settings)
    destination = runtime / "config.yml"
    destination.write_text(json.dumps(settings))
    os.execv(
        sys.executable,
        [sys.executable, str(_TABBY / "main.py"), "--config", str(destination)],
    )


def conversion_args(model: Path, output: Path, work: Path, bits: str) -> list[str]:
    if bits not in ("3", "4", "5", "6", "8"):
        raise ValueError("Invalid draft quantization")
    return ["-i", str(model), "-o", str(output / "draft"), "-w", str(work), "-b", bits, "-d", "0"]


def convert(tokens: list[str]) -> None:
    if len(tokens) != 3 or tokens[:2] != ["tabbyapi", "draft"]:
        raise ValueError("Invalid conversion")
    model, output = Path("/model"), Path("/output")
    inventory(model)
    if any(output.iterdir()):
        raise ValueError("Expected an empty output directory")
    with tempfile.TemporaryDirectory(dir=output) as work:
        argv = conversion_args(model, output, Path(work) / "work", tokens[2])
        _select_device()
        converter = importlib.import_module("exllamav3.conversion.convert_model")
        # The upstream CLI can exit successfully after a preparation failure.
        args, state, ok, error = converter.prepare(converter.parser.parse_args(argv))
        if not ok:
            raise RuntimeError(error)
        converter.main(args, state)
        inventory(output / "draft")


if __name__ == "__main__":
    if sys.argv[1:4] == ["start", "--model", "/model"]:
        start(sys.argv[4:])
    elif sys.argv[1:6] == ["convert", "--model", "/model", "--output", "/output"]:
        convert(sys.argv[6:])
    else:
        raise ValueError("Invalid runtime command")
