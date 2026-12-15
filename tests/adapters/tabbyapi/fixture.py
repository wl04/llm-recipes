"""Artificial dense Qwen3 and Llama shards for CPU and installed-package checks."""

import json
import math
from pathlib import Path

type Tensors = dict[str, tuple[str, tuple[int, ...]]]


def _shard(path: Path, tensors: Tensors) -> None:
    header = {}
    cursor = 0
    for name, (dtype, shape) in tensors.items():
        end = cursor + 2 * math.prod(shape)
        header[name] = {"dtype": dtype, "shape": shape, "data_offsets": [cursor, end]}
        cursor = end
    raw = json.dumps(header).encode()
    raw += b" " * (-len(raw) % 8)
    path.write_bytes(len(raw).to_bytes(8, "little") + raw + bytes(cursor))


def create_model(path: Path) -> Path:
    return write_model(path)


def write_model(
    path: Path,
    *,
    native: bool = True,
    split: bool = False,
    architecture: str = "qwen3",
    omit: str = "",
    bits: int = 4,
    wrong_shape: str = "",
) -> Path:
    path.mkdir(exist_ok=True)
    config: dict[str, object] = {
        "model_type": architecture,
        "num_hidden_layers": 1,
        "hidden_size": 128,
        "num_attention_heads": 2,
        "num_key_value_heads": 1,
        "head_dim": 64,
        "intermediate_size": 256,
        "vocab_size": 128,
        "max_position_embeddings": 8192,
        "tie_word_embeddings": False,
    }
    if native:
        config["quantization_config"] = {"quant_method": "exl3", "bits": bits, "head_bits": 6}
    (path / "config.json").write_text(json.dumps(config))
    (path / "tokenizer.json").write_text('{"model":{"type":"BPE"}}')
    (path / "tokenizer_config.json").write_text('{"chat_template":"{{ messages }}"}')
    dtype = "F16" if native else "BF16"
    tensors: Tensors = {
        "model.embed_tokens.weight": (dtype, (128, 128)),
        "model.norm.weight": (dtype, (128,)),
        "model.layers.0.input_layernorm.weight": (dtype, (128,)),
        "model.layers.0.post_attention_layernorm.weight": (dtype, (128,)),
    }
    if architecture == "qwen3":
        tensors["model.layers.0.self_attn.q_norm.weight"] = (dtype, (64,))
        tensors["model.layers.0.self_attn.k_norm.weight"] = (dtype, (64,))
    for key, rows, cols in (
        ("self_attn.q_proj", 128, 128),
        ("self_attn.k_proj", 64, 128),
        ("self_attn.v_proj", 64, 128),
        ("self_attn.o_proj", 128, 128),
        ("mlp.gate_proj", 256, 128),
        ("mlp.up_proj", 256, 128),
        ("mlp.down_proj", 128, 256),
        ("lm_head", 128, 128),
    ):
        prefix = key if key == "lm_head" else f"model.layers.0.{key}"
        if native:
            width = 96 if key == "lm_head" else 16 * bits
            tensors[prefix + ".suh"] = ("F16", (cols,))
            tensors[prefix + ".svh"] = ("F16", (rows,))
            tensors[prefix + ".trellis"] = ("I16", (cols // 16, rows // 16, width))
        else:
            tensors[prefix + ".weight"] = (dtype, (rows, cols))
    if omit:
        del tensors[omit]
    if wrong_shape:
        tensors[wrong_shape] = (tensors[wrong_shape][0], (16,))
    if split:
        index = {}
        for part in range(2):
            filename = f"model-{part + 1:05}-of-00002.safetensors"
            subset = dict(list(tensors.items())[part::2])
            index.update(dict.fromkeys(subset, filename))
            _shard(path / filename, subset)
        (path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": index}))
    else:
        _shard(path / "model.safetensors", tensors)
    return path
