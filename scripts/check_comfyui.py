#!/usr/bin/env python3
"""Prepare the pinned checkpoint or check the local ComfyUI service and workflow."""

import argparse
import json
import math
import re
import struct
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener, urlopen

import paths
from launcher import Recipe, discover_recipes
from model_artifacts import artifact_path, sha256

ROOT = Path(__file__).resolve().parents[1]
WARM_SEED = 42102
local_urlopen = build_opener(ProxyHandler({})).open


def read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object in {path}")
    return value


@dataclass(frozen=True)
class Checkpoint:
    repository: str
    revision: str
    filename: str
    size_bytes: int
    sha256: str

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"

    def path(self, recipe_root: Path) -> Path:
        return artifact_path(recipe_root, f"models/checkpoints/{self.filename}")


def load_checkpoint(recipe: Recipe) -> Checkpoint:
    path = recipe.directory / "config/models.lock.json"
    lock = read_object(path)
    for key, pattern in (
        ("repository", r"[\w.-]+/[\w.-]+"),
        ("revision", r"[0-9a-f]{40}"),
        ("filename", r"[\w.-]+\.safetensors"),
        ("sha256", r"[0-9a-f]{64}"),
    ):
        if not isinstance(lock.get(key), str) or not re.fullmatch(pattern, lock[key], re.ASCII):
            raise ValueError(f"Invalid {key} in {path}")
    if type(lock.get("size_bytes")) is not int or lock["size_bytes"] <= 0:
        raise ValueError(f"Invalid size_bytes in {path}")
    return Checkpoint(**lock)


def verify_checkpoint(checkpoint: Checkpoint, path: Path) -> None:
    if path.stat().st_size != checkpoint.size_bytes or sha256(path) != checkpoint.sha256:
        raise ValueError(f"Checkpoint size or checksum differs from the lock: {path}")


def prepare_checkpoint(checkpoint: Checkpoint, path: Path) -> None:
    """Publish a verified download without replacing an existing checkpoint."""
    if path.exists():
        verify_checkpoint(checkpoint, path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".comfyui-", dir=path.parent) as temporary:
        stage = Path(temporary) / path.name
        with urlopen(checkpoint.url, timeout=60) as response, stage.open("wb") as output:
            remaining = checkpoint.size_bytes
            while chunk := response.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("Checkpoint download exceeds the locked size")
                output.write(chunk)
        verify_checkpoint(checkpoint, stage)
        try:
            path.hardlink_to(stage)
        except FileExistsError:
            verify_checkpoint(checkpoint, path)


def api_request(
    base: str, route: str, deadline: float, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Timed out waiting for {route}")
    request = Request(
        base + route,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with local_urlopen(request, timeout=remaining) as response:
            value = json.load(response)
    except HTTPError as error:
        with error:
            detail = error.read(8192).decode("utf-8", errors="replace")
        raise ValueError(f"{route}: HTTP {error.code}: {detail}") from error
    except ValueError as error:
        raise ValueError(f"{route}: invalid response JSON") from error
    if not isinstance(value, dict):
        raise ValueError(f"{route}: expected a JSON object")
    return value


def wait_for_history(base: str, prompt_id: str, deadline: float) -> dict[str, Any]:
    """Return the completed job or raise with ComfyUI's node failure details."""
    route = f"/history/{quote(prompt_id, safe='')}"
    while True:
        history = api_request(base, route, deadline)
        if prompt_id in history:
            job = history[prompt_id]
            if not isinstance(job, dict):
                raise ValueError(f"Job {prompt_id}: malformed history entry")
            status = job["status"]
            for event, details in status["messages"]:
                if event in ("execution_error", "execution_interrupted"):
                    raise ValueError(
                        f"Job {prompt_id}: {event} at node {details.get('node_id')} "
                        f"({details.get('node_type')}): {details.get('exception_message', details)}"
                    )
            if status["status_str"] != "success" or not status["completed"]:
                raise ValueError(f"Job {prompt_id} did not succeed: {status}")
            for event, details in status["messages"]:
                if event == "execution_cached" and {"7", "8"}.intersection(details["nodes"]):
                    raise ValueError(f"Job {prompt_id}: sampling or decode was cached")
            return job
        time.sleep(max(0.0, min(0.5, deadline - time.monotonic())))


def verify_png(path: Path, width: int, height: int) -> None:
    """Check native SaveImage's non-interlaced RGB PNG, including compressed pixel data."""
    expected_size = (width * 3 + 1) * height
    pixel_data = bytearray()
    format_header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    with path.open("rb") as stream:
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ValueError(f"Invalid PNG signature: {path}")
        header_seen = False
        while True:
            header = stream.read(8)
            if len(header) != 8:
                raise ValueError(f"Truncated PNG: {path}")
            size, kind = struct.unpack(">I4s", header)
            if size > 2 * expected_size:
                raise ValueError(f"Unexpected PNG chunk size: {path}")
            chunk = stream.read(size)
            checksum = stream.read(4)
            if len(chunk) != size or checksum != struct.pack(">I", zlib.crc32(kind + chunk)):
                raise ValueError(f"Corrupt PNG chunk: {path}")
            if not header_seen:
                if kind != b"IHDR" or chunk != format_header:
                    raise ValueError(f"Expected a {width}x{height} RGB PNG: {path}")
                header_seen = True
            elif kind == b"IDAT":
                pixel_data.extend(chunk)
                if len(pixel_data) > 2 * expected_size:
                    raise ValueError(f"Unexpected PNG data length: {path}")
            elif kind == b"IEND":
                if size or stream.read(1):
                    raise ValueError(f"Invalid PNG end: {path}")
                break
            elif kind[:1].isupper():
                raise ValueError(f"Unsupported critical PNG chunk {kind!r}: {path}")
    decoder = zlib.decompressobj()
    pixels = decoder.decompress(pixel_data, expected_size + 1)
    filters = pixels[:: width * 3 + 1]
    if (
        not decoder.eof
        or decoder.unused_data
        or len(pixels) != expected_size
        or any(x > 4 for x in filters)
    ):
        raise ValueError(f"Invalid PNG pixel data: {path}")


@dataclass(frozen=True)
class Generation:
    path: Path
    job: str
    seconds: float
    seed: int


def run_workflow(
    base: str, graph: dict[str, Any], output: Path, timeout: float, phase: str
) -> Generation:
    started = time.monotonic()
    response = api_request(base, "/prompt", started + timeout, {"prompt": graph})
    prompt_id = response.get("prompt_id")
    if not isinstance(prompt_id, str) or not prompt_id:
        raise ValueError(f"/prompt returned no job ID: {response}")
    job = wait_for_history(base, prompt_id, started + timeout)
    elapsed = time.monotonic() - started
    (image,) = job["outputs"]["9"]["images"]
    filename = image["filename"]
    if image["type"] != "output" or Path(filename).name != filename:
        raise ValueError(f"Job {prompt_id} returned invalid output image metadata: {image}")
    saved = artifact_path(output, str(Path(image["subfolder"]) / filename))
    dimensions = graph["4"]["inputs"]
    width, height = dimensions["width"], dimensions["height"]
    verify_png(saved, width, height)
    seed = graph["7"]["inputs"]["seed"]
    print(f"{phase}: {elapsed:.2f}s, seed {seed}, {width}x{height}, job {prompt_id}: {saved}")
    return Generation(saved, prompt_id, elapsed, seed)


def check_service(base: str, lock: dict[str, Any], timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            stats = api_request(base, "/system_stats", min(deadline, time.monotonic() + 2.0))
        except (URLError, ConnectionError, TimeoutError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if not isinstance(reason, (ConnectionError, TimeoutError)):
                raise
        else:
            break
        time.sleep(max(0.0, min(0.5, deadline - time.monotonic())))
    else:
        raise TimeoutError("Timed out waiting for /system_stats")
    system = stats["system"]
    devices = stats["devices"]
    if len(devices) != 1 or lock["gpu_name"] not in devices[0]["name"]:
        raise ValueError(f"Expected only the {lock['gpu_name']} in /system_stats; found {devices}")
    if (
        system["comfyui_version"] != lock["comfyui_version"]
        or system["pytorch_version"] != lock["torch_version"]
    ):
        raise ValueError(f"Unexpected ComfyUI or Torch version in /system_stats: {system}")
    print(
        f"ComfyUI {system['comfyui_version']}, Torch {system['pytorch_version']}, "
        f"{devices[0]['name']}"
    )
    return stats


def check_generation(
    recipe: Recipe, base: str, data: Path, timeout: float
) -> tuple[Generation, Generation]:
    checkpoint = load_checkpoint(recipe)
    target = checkpoint.path(data)
    if not target.is_file():
        raise ValueError(f"Checkpoint missing: {target}; run with --prepare first")
    verify_checkpoint(checkpoint, target)
    graph = read_object(recipe.runtime_source / "workflows/smoke.json")
    size = graph["4"]["inputs"]
    if (size["width"], size["height"]) != (512, 512):
        raise ValueError("Expected a 512x512 ComfyUI smoke graph")
    if graph["1"]["inputs"]["ckpt_name"] != checkpoint.filename:
        raise ValueError("Smoke graph and checkpoint lock disagree")
    cold = run_workflow(base, graph, data / "output", timeout, "cold")
    graph["7"]["inputs"]["seed"] = WARM_SEED
    warm = run_workflow(base, graph, data / "output", timeout, "warm")
    if cold.path == warm.path:
        raise ValueError("Both jobs reported the same output path")
    return cold, warm


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Download and verify the checkpoint")
    mode.add_argument("--service-only", action="store_true", help="Check /system_stats only")
    parser.add_argument("--models", type=Path, default=paths.data_home(), help="Host data root")
    parser.add_argument("--port", type=int, help="Published host port (defaults to recipe port)")
    parser.add_argument(
        "--timeout", type=float, default=300.0, help="Maximum seconds per request/job"
    )
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    try:
        recipe = discover_recipes(ROOT / "recipes")["comfyui"]
        data = args.models.expanduser().resolve() / recipe.data_subpath
        if args.prepare:
            checkpoint = load_checkpoint(recipe)
            target = checkpoint.path(data)
            print(f"Preparing {checkpoint.size_bytes:,}-byte checkpoint: {target}", flush=True)
            prepare_checkpoint(checkpoint, target)
            print(f"Verified SHA-256 {checkpoint.sha256}: {target}")
            return 0
        port = recipe.port if args.port is None else args.port
        if not 1 <= port <= 65535:
            parser.error("--port must be between 1 and 65535")
        base = f"http://127.0.0.1:{port}"
        versions = read_object(recipe.runtime_directory / "container/versions.lock.json")
        check_service(base, versions, args.timeout)
        if not args.service_only:
            check_generation(recipe, base, data, args.timeout)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, zlib.error) as error:
        parser.exit(1, f"ComfyUI check failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
