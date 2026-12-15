"""Tiny GGUF v3 and native pack examples; not usable inference weights."""

import json
import struct
from pathlib import Path

from llm_recipes.application.models import ModelFile
from llm_recipes.application.models.sources import PinnedFile


def _string(text: str) -> bytes:
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


# All tensors occupy 32 bytes except the final Q8_0 matrix (68 bytes).
type Tensor = tuple[str, int, tuple[int, ...]]
TENSORS: tuple[Tensor, ...] = (
    ("token_embd.weight", 1, (4, 4)),
    ("output_norm.weight", 0, (8,)),
    ("blk.0.ffn_gate_inp.weight", 0, (4, 2)),
    ("blk.0.ffn_gate_exps.weight", 1, (4, 2, 2)),
    ("blk.0.ffn_up_exps.weight", 1, (4, 2, 2)),
    ("blk.0.ffn_down_exps.weight", 1, (2, 4, 2)),
    ("blk.1.ffn_gate_inp.weight", 0, (4, 2)),
    ("blk.1.ffn_gate_exps.weight", 1, (4, 2, 2)),
    ("blk.1.ffn_up_exps.weight", 1, (4, 2, 2)),
    ("blk.1.ffn_down_exps.weight", 1, (2, 4, 2)),
    ("per_layer_token_embd.weight", 1, (4, 4)),
    ("blk.0.attn_q.weight", 8, (32, 2)),
)
DENSE_PREFIX: tuple[Tensor, ...] = (
    ("blk.0.ffn_gate.weight", 0, (4, 2)),
    ("blk.0.ffn_up.weight", 0, (4, 2)),
    ("blk.0.ffn_down.weight", 0, (2, 4)),
)
_PAYLOAD = 11 * 32 + 68


def gguf(*, tensors: tuple[Tensor, ...] = TENSORS, blocks: int = 2) -> bytes:
    """Return two routing blocks with two experts each and one native dense matrix by default."""
    fields = {
        "general.architecture": "qwen4exp",
        "tokenizer.ggml.model": "gpt2",
        "qwen4exp.context_length": 131072,
        "qwen4exp.block_count": blocks,
        "qwen4exp.expert_count": 2,
        "qwen4exp.embedding_length": 2560,
        "qwen4exp.attention.head_count": 20,
        "qwen4exp.attention.head_count_kv": 1,
    }
    raw = struct.pack("<4sIQQ", b"GGUF", 3, len(tensors), len(fields))
    for key, value in fields.items():
        raw += _string(key)
        if isinstance(value, str):
            raw += struct.pack("<I", 8) + _string(value)
        else:
            raw += struct.pack("<II", 4, value)
    for i, (name, dtype, shape) in enumerate(tensors):
        raw += _string(name) + struct.pack(f"<I{len(shape)}QIQ", len(shape), *shape, dtype, i * 32)
    payload = (len(tensors) - 1) * 32 + (68 if tensors[-1][1] == 8 else 32)
    return raw + bytes(-len(raw) % 32 + payload)


def write_pack(
    root: Path, files: tuple[ModelFile | PinnedFile, ...], *, compat_bf16: bool = True
) -> None:
    """Write the mandatory iq_pack v3 metadata for a fake external executor."""
    pack = root / "pack"
    (pack / "tokenizer").mkdir(parents=True)
    for name in ("vocab.json", "tokenizer.json", "chat_template.jinja"):
        (pack / "tokenizer" / name).write_text("{}")
    (pack / "dense.bin").write_bytes(bytes(256))
    shards = [{"name": Path(file.name).name, "size": file.size} for file in files]
    (pack / "conversions.json").write_text(
        json.dumps({"source_shards": shards, "compat_bf16": compat_bf16})
    )
    if compat_bf16:
        (pack / "compat-bf16.json").write_text("{}")
    first = shards[0]["name"]
    rows = (
        "token_embd.weight 0 5 0 32 0 32 4 4 0 0 1",
        "output_norm.weight 0 2 64 32 64 32 8 0 0 0 1",
        "blk.0.ffn_gate_inp.weight 0 4 128 16 128 16 4 2 0 0 1",
        "blk.1.ffn_gate_inp.weight 0 4 192 16 192 16 4 2 0 0 1",
        "blk.0.attn_q.weight 0 0 0 0 256 0 32 2 8 0 32",
    )
    (pack / "index.txt").write_text(
        f"# strata pack index v3 fixture from {first}\n"
        "# align 64 pool 256 tensors 5\n" + "".join(row + " 0" * 7 + "\n" for row in rows)
    )
    gate = files[0].size - _PAYLOAD + 96
    (pack / "native_experts.txt").write_text(
        "# strata native experts v3: layer gu_type d_type offset blob_bytes gate_off up_off "
        f"down_off [shard] (n_expert 2, total 192; absolute offsets in {first}, "
        "or in the named shard beside it)\n"
        f"0 1 1 0 48 {gate} {gate + 32} {gate + 64}\n"
        f"1 1 1 96 48 {gate + 128} {gate + 160} {gate + 192}\n"
    )
