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


def safetensors(tensor: str) -> bytes:
    header = json.dumps({tensor: {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    return struct.pack("<Q", len(header)) + header + bytes(4)
