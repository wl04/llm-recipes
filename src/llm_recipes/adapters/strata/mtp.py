"""Validate a local BF16 MTP inventory before the image checks its own tensor pins."""

import hashlib
import math
import re
from pathlib import Path

from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.application.runtimes.bundles import check_sha256
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.json_input import document, fields, positive_integer

REPOSITORY = "Qwen/Qwen3.8-Flash-Next"
REVISION = "de4b8e4d43b917e7706784d8bb445c9af86a3540"
PINS: Options = (("repository", REPOSITORY), ("revision", REVISION))
_LIMIT = 4 << 20


def _records(raw: object, extra: set[str]) -> dict[str, dict[str, object]]:
    if not isinstance(raw, list) or not 0 < len(raw) <= 16384:
        raise Problem(Reason.INVALID, "Expected a bounded MTP tensor table")
    result: dict[str, dict[str, object]] = {}
    for value in raw:
        row = fields(value, {"name", "dtype", "shape"} | extra, "MTP tensor")
        name, shape = row["name"], row["shape"]
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"mtp\.[A-Za-z0-9_.-]{1,240}", name)
            or name in result
            or row["dtype"] != "BF16"
            or not isinstance(shape, list)
            or not 1 <= len(shape) <= 8
            or not all(type(n) is int and 0 < n <= 2**48 for n in shape)
        ):
            raise Problem(Reason.INVALID, "Invalid or duplicate MTP tensor")
        result[name] = row
    return result


def _verify_tensor(info: dict[str, object], record: dict[str, object], file: ModelFile) -> None:
    start, end, shape, shard = info["start"], info["end"], info["shape"], info["shard"]
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start <= end < 2**63
        or not isinstance(shard, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.safetensors", shard)
        or not isinstance(shape, list)
        or shape != record["shape"]
        or positive_integer(info["bytes"], "MTP bytes") != 2 * math.prod(shape)
        or end - start + 1 != info["bytes"]
        or file.size != info["bytes"]
        or file.sha256 != check_sha256(record["sha256"])
        or record["file"] != f"tensors/{record['name']}.bin"
    ):
        raise Problem(Reason.CHANGED, "MTP tensor range, shape or digest mismatch")


def mtp_variant(files: tuple[ModelFile, ...], inventory: bytes, manifest: bytes) -> Variant:
    """Bind already hashed local files to both records without executing model code."""
    by_name = {Path(file.name).name: file for file in files}
    if len(by_name) != len(files):
        raise Problem(Reason.INVALID, "Colliding MTP basenames")
    for name, raw in (("mtp-inventory.json", inventory), ("mtp-manifest.json", manifest)):
        item = by_name.pop(name, None)
        if (
            not item
            or len(raw) > _LIMIT
            or len(raw) != item.size
            or hashlib.sha256(raw).hexdigest() != item.sha256
        ):
            raise Problem(Reason.CHANGED, "Missing or changed MTP record", name)
    metadata = fields(document(inventory, limit=_LIMIT), {"repo", "total_bytes", "tensors"}, "MTP")
    rows = _records(metadata["tensors"], {"shard", "start", "end", "bytes"})
    wrapped = document(b'{"items":' + manifest + b"}", limit=_LIMIT + 10)
    records = _records(fields(wrapped, {"items"}, "MTP manifest")["items"], {"file", "sha256"})
    if (
        metadata["repo"] != f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/"
        or positive_integer(metadata["total_bytes"], "MTP bytes")
        != sum(f.size for f in by_name.values())
        or rows.keys() != records.keys()
        or set(by_name) != {f"{name}.bin" for name in rows}
    ):
        raise Problem(Reason.CHANGED, "MTP source differs from pinned checkpoint layout")
    for name, row in rows.items():
        _verify_tensor(row, records[name], by_name[f"{name}.bin"])
    return Variant("strata-mtp", "qwen4exp", ("BF16",), tuple(sorted(rows)), files, PINS)
