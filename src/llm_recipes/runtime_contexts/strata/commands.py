"""Strata v0.2.28 image entry points. All acquisition happens outside these commands."""

import ast
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STRATA = Path("/opt/src/strata")
TOOLS = STRATA / "tools"
REVISION = "de4b8e4d43b917e7706784d8bb445c9af86a3540"


def _record(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read((4 << 20) + 1)
    if len(raw) > 4 << 20:
        raise ValueError("Oversized Strata metadata")
    return raw.decode()


def _pins(tool: Path) -> dict[str, str]:
    values: dict[str, object] = {}
    for node in ast.parse(_record(tool)).body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in {"PINNED_REVISION", "SHA256"}:
                if target.id in values:
                    raise ValueError("Ambiguous Strata MTP pin")
                values[target.id] = ast.literal_eval(node.value)
    table = values.get("SHA256")
    if (
        values.get("PINNED_REVISION") != REVISION
        or not isinstance(table, dict)
        or not table
        or not all(
            re.fullmatch(r"mtp\.[A-Za-z0-9_.-]+", name) and re.fullmatch("[a-f0-9]{64}", digest)
            for name, digest in table.items()
        )
    ):
        raise ValueError("Invalid Strata MTP pins")
    return table


def mtp_source(model: Path, stage: Path, tool: Path) -> None:
    """Reconstruct the converter layout only from the pinned tensor table."""
    pins = _pins(tool)
    inventory = json.loads(_record(model / "mtp-inventory.json"))
    manifest = json.loads(_record(model / "mtp-manifest.json"))
    if (
        inventory["repo"] != f"https://huggingface.co/Qwen/Qwen3.8-Flash-Next/resolve/{REVISION}/"
        or not isinstance(manifest, list)
        or len(manifest) != len(pins)
    ):
        raise ValueError("Different or incomplete Strata MTP source")
    (stage / "tensors").mkdir(parents=True)
    for row in manifest:
        name = row["name"]
        shape = row["shape"]
        if (
            name not in pins
            or row["dtype"] != "BF16"
            or row["file"] != f"tensors/{name}.bin"
            or row["sha256"] != pins[name]
            or not isinstance(shape, list)
            or not 1 <= len(shape) <= 8
            or not all(type(dim) is int and 0 < dim <= 2**48 for dim in shape)
        ):
            raise ValueError("Invalid MTP tensor metadata")
        source = model / f"{name}.bin"
        if source.stat().st_size != 2 * math.prod(shape):
            raise ValueError("Invalid MTP tensor size")
        target = stage / "tensors" / source.name
        shutil.copyfile(source, target)
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pins.pop(name):
                raise ValueError("MTP tensor checksum mismatch")
    for record in ("mtp-manifest.json", "mtp-inventory.json"):
        shutil.copyfile(model / record, stage / record)


def _shards(model: Path) -> list[Path]:
    files = sorted(p for p in model.glob("*.gguf") if p.name != "projector.gguf")
    if not files or not all(p.is_file() and not p.is_symlink() for p in files):
        raise ValueError("Missing GGUF model files")
    split = re.fullmatch(r"(.+)-\d{5}-of-\d{5}\.gguf", files[0].name)
    if (split or len(files) > 1) and (
        not split
        or any(
            p.name != f"{split[1]}-{i:05}-of-{len(files):05}.gguf" for i, p in enumerate(files, 1)
        )
    ):
        raise ValueError("Incomplete GGUF shard set")
    return files


def _tool(name: str, *args: str) -> None:
    subprocess.run([sys.executable, str(TOOLS / name), *args], check=True)


def convert(model: Path, output: Path, tokens: list[str]) -> None:
    if any(output.iterdir()):
        raise ValueError("Expected an empty conversion directory")
    match tokens:
        case ["pack", "bf16" | "native"]:
            flags = ["--compat-bf16"] if tokens[1] == "bf16" else []
            _tool(
                "iq_pack.py",
                "--gguf",
                str(_shards(model)[0]),
                "--out",
                str(output / "pack"),
                *flags,
            )
        case ["projector"]:
            (projector,) = model.glob("*.gguf")
            subprocess.run(
                [
                    "/opt/build/quantize/bin/llama-quantize",
                    projector,
                    output / "projector.gguf",
                    "Q8_0",
                ],
                check=True,
            )
        case ["mtp"]:
            os.environ["STRATA_MTP_REVISION"] = REVISION
            with tempfile.TemporaryDirectory(dir=output) as temporary:
                source = Path(temporary) / "source"
                intermediate = Path(temporary) / "mtp.gguf"
                mtp_source(model, source, TOOLS / "mtp_fetch.py")
                _tool(
                    "mtp_pack.py",
                    "--src",
                    str(source),
                    "--experts",
                    "q2_0",
                    "--out",
                    str(intermediate),
                )
                _tool("mtp_rt.py", "--gguf", str(intermediate), "--out", str(output / "mtp"))
                shutil.copyfile(STRATA / "data/draft_vocab.bin", output / "mtp/draft_vocab.bin")
        case _:
            raise ValueError("Invalid Strata conversion settings")


def config(model: Path, tokens: list[str]) -> dict[str, object]:
    context, vision, draft, model_id = tokens
    if (
        not re.fullmatch("[1-9][0-9]{3,5}", context)
        or not 1024 <= int(context) <= 131072
        or int(context) % 256
        or vision not in {"vision", "text"}
        or draft not in {"plain", "mtp"}
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", model_id)
    ):
        raise ValueError("Invalid Strata service settings")
    files = _shards(model)
    args = [
        "--pack",
        str(model / "pack"),
        "--native",
        str(files[0]),
        "--ple-gguf",
        str(files[-1]),
        "--expert-profile",
        str(STRATA / "data/expert-profile.bin"),
        "--expert-cache",
        "auto",
        "--prefill",
        "auto",
        "--spec",
        "4" if draft == "mtp" else "0",
        "--spec-min-p",
        "0.5",
        "--max-context",
        context,
        "--kv",
        "int8",
        "--resident-experts",
    ]
    result: dict[str, object] = {
        "exe": "/opt/strata/bin/strata",
        "args": args,
        "cwd": str(STRATA),
        "tokenizer": str(model / "pack/tokenizer"),
        "model_name": model_id,
        "log": "/tmp/strata-engine.log",
        "port": 8000,
        "backend": "hip",
        "drafting": "mtp" if draft == "mtp" else "off",
        "env": {"STRATA_ROUTE_TAIL_SKIP": "0"},
    }
    if draft == "mtp":
        args.extend(["--mtp", str(model / "mtp")])
    if vision == "vision":
        args.append("--vision")
        result["vision"] = {
            "exe": "/opt/strata/bin/strata-vision",
            "mmproj": str(model / "projector.gguf"),
            "model": str(files[0]),
            "gpu": False,
            "min_tokens": 1024,
            "max_tokens": 1024,
        }
    return result


def main(argv: list[str]) -> None:
    if (
        Path("/opt/build/versions.lock.json").read_bytes()
        != Path("/runtime/versions.lock.json").read_bytes()
    ):
        raise ValueError("Image source pins differ from Strata bundle")
    model = Path("/model")
    match argv:
        case ["convert", "--model", "/model", "--output", "/output", *tokens]:
            convert(model, Path("/output"), tokens)
        case ["start", "--model", "/model", *tokens]:
            settings = config(model, tokens)
            subprocess.run(["/opt/strata/bin/check_hip"], check=True)
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as stream:
                json.dump(settings, stream)
            os.execv(
                sys.executable,
                [
                    sys.executable,
                    "-m",
                    "serve.server",
                    "--engine",
                    "strata",
                    "--config",
                    stream.name,
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8000",
                    "--offline",
                    "--no-api-key",
                ],
            )
        case _:
            raise ValueError("Invalid Strata command")


if __name__ == "__main__":
    main(sys.argv[1:])
