"""Fetch approved BF16 tensors from an immutable Hugging Face checkpoint."""

import hashlib
import json
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, cast
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from strata_mtp_pin import STRATA_MTP_REPOSITORY

_INDEX = "model.safetensors.index.json"
_SHARD = re.compile(r"model(?:-[0-9]{5}-of-[0-9]{5})?\.safetensors")
_MAX_METADATA_BYTES = 64 << 20
_BUFFER_BYTES = 1 << 20


class _HuggingFaceRedirects(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> Request | None:
        target = urlsplit(newurl)
        host = target.hostname or ""
        if (
            target.scheme != "https"
            or target.username is not None
            or target.port not in (None, 443)
            or not (
                host in ("huggingface.co", "hf.co") or host.endswith((".huggingface.co", ".hf.co"))
            )
        ):
            raise ValueError("MTP checkpoint redirected outside Hugging Face")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(request: Request) -> HTTPResponse:
    return cast(
        HTTPResponse,
        build_opener(ProxyHandler({}), _HuggingFaceRedirects()).open(request, timeout=60),
    )


@contextmanager
def _range(
    url: str, offset: int, length: int, *, shard_size: int | None = None
) -> Iterator[tuple[HTTPResponse, int]]:
    end = offset + length - 1
    request = Request(url, headers={"Range": f"bytes={offset}-{end}"})
    with _open(request) as response:
        match = re.fullmatch(
            rf"bytes {offset}-{end}/([0-9]+)", response.headers.get("Content-Range", "")
        )
        if response.status != 206 or not match:
            raise ValueError("Invalid HTTP range for the pinned MTP checkpoint")
        total = int(match[1])
        if total <= end or (shard_size is not None and total != shard_size):
            raise ValueError("Invalid shard size for the pinned MTP checkpoint")
        yield response, total


def _chunks(response: HTTPResponse, length: int) -> Iterator[bytes]:
    remaining = length
    while remaining:
        chunk = response.read(min(_BUFFER_BYTES, remaining))
        if not chunk:
            raise ValueError("Truncated response for the pinned MTP checkpoint")
        remaining -= len(chunk)
        yield chunk
    if response.read(1):
        raise ValueError("Oversized response for the pinned MTP checkpoint")


def _metadata(contents: bytes) -> object:
    try:
        return json.loads(contents)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid JSON metadata in the pinned MTP checkpoint") from error


@dataclass(frozen=True)
class _Tensor:
    name: str
    filename: str
    shard_size: int
    offset: int
    size_bytes: int
    shape: tuple[int, ...]
    sha256: str


def _resolve(base_url: str, hashes: dict[str, str]) -> tuple[_Tensor, ...]:
    with _open(Request(base_url + _INDEX)) as response:
        contents = response.read(_MAX_METADATA_BYTES + 1)
        if response.status != 200 or len(contents) > _MAX_METADATA_BYTES:
            raise ValueError("Invalid index response for the pinned MTP checkpoint")
    index = _metadata(contents)
    weights = index.get("weight_map") if isinstance(index, dict) else None
    if (
        not isinstance(weights, dict)
        or {name for name in weights if name.startswith("mtp.")} != hashes.keys()
    ):
        raise ValueError("Pinned checkpoint index differs from the MTP tensor table")
    shards: dict[str, list[str]] = {}
    for name in sorted(hashes):
        filename = weights[name]
        if not isinstance(filename, str) or not _SHARD.fullmatch(filename):
            raise ValueError("Invalid shard name in the pinned MTP checkpoint")
        shards.setdefault(filename, []).append(name)
    tensors = []
    for filename, names in shards.items():
        url = base_url + filename
        with _range(url, 0, 8) as (response, shard_size):
            header_size = int.from_bytes(b"".join(_chunks(response, 8)), "little")
        if not 0 < header_size <= min(_MAX_METADATA_BYTES, shard_size - 8):
            raise ValueError("Invalid safetensors header size for the pinned MTP checkpoint")
        with _range(url, 8, header_size, shard_size=shard_size) as (response, _):
            header = _metadata(b"".join(_chunks(response, header_size)))
        for name in names:
            tensor = header.get(name) if isinstance(header, dict) else None
            if not isinstance(tensor, dict) or tensor.get("dtype") != "BF16":
                raise ValueError(f"Missing BF16 tensor in the pinned MTP checkpoint: {name}")
            shape, offsets = tensor.get("shape"), tensor.get("data_offsets")
            if (
                not isinstance(shape, list)
                or not shape
                or not all(type(dim) is int and dim > 0 for dim in shape)
                or not isinstance(offsets, list)
                or len(offsets) != 2
                or not all(type(offset) is int and offset >= 0 for offset in offsets)
                or offsets[1] - offsets[0] != 2 * math.prod(shape)
                or 8 + header_size + offsets[1] > shard_size
            ):
                raise ValueError(
                    f"Invalid BF16 tensor metadata in the pinned MTP checkpoint: {name}"
                )
            tensors.append(
                _Tensor(
                    name,
                    filename,
                    shard_size,
                    8 + header_size + offsets[0],
                    offsets[1] - offsets[0],
                    tuple(shape),
                    hashes[name],
                )
            )
    return tuple(tensors)


def fetch_mtp_tensors(stage: Path, repository: str, revision: str, hashes: dict[str, str]) -> None:
    """Resolve ranges from the locked checkpoint, then fetch and verify typed tensor pins."""
    if repository != STRATA_MTP_REPOSITORY or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Invalid approved MTP checkpoint")
    base_url = f"https://huggingface.co/{repository}/resolve/{revision}/"
    tensors = _resolve(base_url, hashes)
    (stage / "tensors").mkdir(parents=True, exist_ok=True)
    inventory, manifest = [], []
    for tensor in tensors:
        relative = f"tensors/{tensor.name}.bin"
        path = stage / relative
        valid = False
        if path.is_file() and path.stat().st_size == tensor.size_bytes:
            with path.open("rb") as stream:
                valid = hashlib.file_digest(stream, "sha256").hexdigest() == tensor.sha256
        if not valid:
            digest = hashlib.sha256()
            with TemporaryDirectory(dir=path.parent) as temporary:
                partial = Path(temporary) / path.name
                with (
                    partial.open("xb") as stream,
                    _range(
                        base_url + tensor.filename,
                        tensor.offset,
                        tensor.size_bytes,
                        shard_size=tensor.shard_size,
                    ) as (response, _),
                ):
                    for chunk in _chunks(response, tensor.size_bytes):
                        digest.update(chunk)
                        stream.write(chunk)
                if digest.hexdigest() != tensor.sha256:
                    raise ValueError(f"MTP tensor checksum mismatch: {tensor.name}")
                partial.replace(path)
        entry = {"name": tensor.name, "shape": tensor.shape, "dtype": "BF16"}
        inventory.append(
            {
                **entry,
                "shard": tensor.filename,
                "start": tensor.offset,
                "end": tensor.offset + tensor.size_bytes - 1,
                "bytes": tensor.size_bytes,
            }
        )
        manifest.append({**entry, "file": relative, "sha256": tensor.sha256})
    (stage / "mtp-inventory.json").write_text(
        json.dumps(
            {
                "repo": base_url,
                "total_bytes": sum(t.size_bytes for t in tensors),
                "tensors": inventory,
            }
        )
    )
    (stage / "mtp-manifest.json").write_text(json.dumps(manifest))
