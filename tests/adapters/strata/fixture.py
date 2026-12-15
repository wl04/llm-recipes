"""Tiny GGUF v3 and native pack examples; not usable inference weights."""

import json
import struct
from pathlib import Path

from llm_recipes.application.models import ModelFile


def _string(text: str) -> bytes:
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


def gguf() -> bytes:
    """Return a one-block structural example using aligned F16 and F32 rows."""
    fields = {
        "general.architecture": "qwen4exp",
        "tokenizer.ggml.model": "gpt2",
        "qwen4exp.context_length": 131072,
        "qwen4exp.block_count": 1,
        "qwen4exp.embedding_length": 2560,
        "qwen4exp.attention.head_count": 20,
        "qwen4exp.attention.head_count_kv": 2,
    }
    names = (
        "token_embd.weight",
        "output_norm.weight",
        "blk.0.ffn_gate_exps.weight",
        "blk.0.ffn_up_exps.weight",
        "blk.0.ffn_down_exps.weight",
        "per_layer_token_embd.weight",
    )
    raw = struct.pack("<4sIQQ", b"GGUF", 3, len(names), len(fields))
    for key, value in fields.items():
        raw += _string(key)
        if isinstance(value, str):
            raw += struct.pack("<I", 8) + _string(value)
        else:
            raw += struct.pack("<II", 4, value)
    for i, name in enumerate(names):
        raw += _string(name) + struct.pack("<IQIQ", 1, 16 if i else 8, int(i > 0), i * 32)
    return raw + bytes(-len(raw) % 32 + len(names) * 32)


def write_pack(root: Path, files: tuple[ModelFile, ...], *, compat_bf16: bool = True) -> None:
    """Write the mandatory iq_pack v3 metadata for a fake external executor."""
    pack = root / "pack"
    (pack / "tokenizer").mkdir(parents=True)
    for name in ("vocab.json", "tokenizer.json", "chat_template.jinja"):
        (pack / "tokenizer" / name).write_text("{}")
    (pack / "dense.bin").write_bytes(b"abcd")
    shards = [{"name": Path(file.name).name, "size": file.size} for file in files]
    (pack / "conversions.json").write_text(
        json.dumps({"source_shards": shards, "compat_bf16": compat_bf16})
    )
    if compat_bf16:
        (pack / "compat-bf16.json").write_text("{}")
    (pack / "index.txt").write_text(
        f"# strata pack index v3 fixture from {shards[0]['name']}\n"
        "# align 32 pool 4 tensors 1\n"
        "token_embd.weight 0 0 0 4" + " 0" * 14 + "\n"
    )
    (pack / "native_experts.txt").write_text("# strata native experts v4:\n0 0 0 0 0 0 1 2\n")
