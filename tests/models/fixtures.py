"""Tiny synthetic model containers without real weights."""

import json
import struct


def _text(text: str) -> bytes:
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


def gguf(
    architecture: str,
    *,
    tensor: str = "weight",
    shard: int = 0,
    count: int = 1,
    dtype: int = 0,
    elements: int = 4,
    payload: int | None = None,
) -> bytes:
    header = (
        struct.pack("<4sIQQ", b"GGUF", 3, 1, 4)
        + _text("general.architecture")
        + struct.pack("<I", 8)
        + _text(architecture)
        + _text("tokenizer.ggml.model")
        + struct.pack("<I", 8)
        + _text("local")
        + _text("split.no")
        + struct.pack("<IH", 2, shard)
        + _text("split.count")
        + struct.pack("<IH", 2, count)
        + _text(tensor)
        + struct.pack("<IQIQ", 1, elements, dtype, 0)
    )
    size = payload if payload is not None else (8 if dtype == 1 else 16)
    return header + bytes(-len(header) % 32) + bytes(size)


def split_gguf(shard: int, *, metadata_only: bool = False, total: int | None = None) -> bytes:
    """Two-shard GGUF with model metadata on shard zero only."""
    tensors = 1 if metadata_only else 2
    fields = [
        _text("split.no") + struct.pack("<IH", 2, shard),
        _text("split.count") + struct.pack("<IH", 2, 2),
        _text("split.tensors.count") + struct.pack("<Ii", 5, tensors if total is None else total),
    ]
    if shard == 0:
        fields.append(_text("general.architecture") + struct.pack("<I", 8) + _text("qwen4exp"))
    count = 0 if metadata_only and shard == 0 else 1
    header = struct.pack("<4sIQQ", b"GGUF", 3, count, len(fields)) + b"".join(fields)
    if count:
        header += _text(f"blk.{shard}.attn_q.weight") + struct.pack("<IQIQ", 1, 4, 1, 0)
    return header + bytes(-len(header) % 32) + bytes(count * 8)


def safetensors(tensor: str) -> bytes:
    header = json.dumps({tensor: {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + bytes(4)
