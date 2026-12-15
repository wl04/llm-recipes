"""Supported dense text layouts from verified safetensors and configuration facts."""

import math
import re
from dataclasses import dataclass

from llm_recipes.application.models import Variant
from llm_recipes.domain.contracts import Scalar, validate_options

_INDEX = "model.safetensors.index.json"
_TOKENIZER = {
    "tokenizer.json",
    "tokenizer_config.json",
    "tokenizer.model",
    "special_tokens_map.json",
    "chat_template.jinja",
    "vocab.json",
    "merges.txt",
}
_SUPPORT = {
    *_TOKENIZER,
    _INDEX,
    "config.json",
    "quantization_config.json",
    "generation_config.json",
}


@dataclass(frozen=True, slots=True)
class Geometry:
    architecture: str
    layers: int
    hidden: int
    intermediate: int
    heads: int
    kv_heads: int
    head_dim: int
    vocab: int
    context: int
    tied: bool
    tokenizer: tuple[tuple[str, str], ...]

    @property
    def kv_elements(self) -> int:
        return 2 * self.layers * self.kv_heads * self.head_dim


@dataclass(frozen=True, slots=True)
class Layout:
    geometry: Geometry
    weight_bytes: int
    bits: int | None


def _files(model: Variant) -> bool:
    names = {item.name for item in model.files}
    if len(names) != len(model.files) or not {"config.json", "tokenizer_config.json"} <= names:
        return False
    if not {"tokenizer.json", "tokenizer.model"} & names:
        return False
    if any(
        type(item.size) is not int
        or not 0 < item.size < 2**63
        or not re.fullmatch("[0-9a-f]{64}", item.sha256)
        for item in model.files
    ):
        return False
    weights = names - _SUPPORT
    if not weights or (len(weights) > 1 and _INDEX not in names):
        return False
    for name in weights:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,239}\.safetensors", name):
            return False
        split = re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.safetensors", name)
        if split:
            return weights == {
                f"{split[1]}-{i:05}-of-{len(weights):05}.safetensors"
                for i in range(1, len(weights) + 1)
            }
    return True


def _geometry(model: Variant, facts: dict[str, Scalar]) -> Geometry | None:
    def number(key: str) -> int:
        value = facts.get(key)
        return value if type(value) is int and 0 < value <= 1 << 24 else 0

    layers = number("num_hidden_layers")
    hidden = number("hidden_size")
    intermediate = number("intermediate_size")
    heads = number("num_attention_heads")
    kv_heads = number("num_key_value_heads")
    vocab = number("vocab_size")
    limit = number("max_position_embeddings")
    tied = facts.get("tie_word_embeddings", False)
    if (
        model.architecture not in ("qwen3", "llama")
        or not 1 <= layers <= 512
        or not all((hidden, intermediate, heads, kv_heads, vocab, limit))
        or heads % kv_heads
        or not isinstance(tied, bool)
        or ("head_dim" not in facts and hidden % heads)
    ):
        return None
    head_dim = number("head_dim") if "head_dim" in facts else hidden // heads
    if not head_dim or any(n % 16 for n in (hidden, intermediate, head_dim)):
        return None
    tokenizer = tuple(sorted((f.name, f.sha256) for f in model.files if f.name in _TOKENIZER))
    return Geometry(
        model.architecture,
        layers,
        hidden,
        intermediate,
        heads,
        kv_heads,
        head_dim,
        vocab,
        limit,
        tied,
        tokenizer,
    )


def _shapes(geometry: Geometry, facts: dict[str, Scalar], bits: int | None) -> dict[str, str]:
    expected: dict[str, str] = {}

    def dense(key: str, *shape: int) -> None:
        name = key + ".weight"
        dtype = "BF16" if str(facts.get("tensor." + name)).startswith("BF16:") else "F16"
        expected[name] = ":".join((dtype, *map(str, shape)))

    def linear(key: str, width: int, output: int, bpw: int | None = bits) -> None:
        if bpw is None:
            dense(key, output, width)
            return
        # EXL3 stores one I16 trellis per 16x16 tile, with independent head precision.
        expected[key + ".suh"] = f"F16:{width}"
        expected[key + ".svh"] = f"F16:{output}"
        expected[key + ".trellis"] = f"I16:{width // 16}:{output // 16}:{16 * bpw}"

    hidden, intermediate = geometry.hidden, geometry.intermediate
    query = geometry.heads * geometry.head_dim
    kv = geometry.kv_heads * geometry.head_dim
    dense("model.embed_tokens", geometry.vocab, hidden)
    dense("model.norm", hidden)
    if not geometry.tied:
        if bits is None or "tensor.lm_head.weight" in facts:
            dense("lm_head", geometry.vocab, hidden)
        else:
            size = str(facts.get("tensor.lm_head.trellis")).split(":")[-1]
            bpw = next((n for n in range(2, 9) if size == str(16 * n)), 0)
            if not bpw or geometry.vocab % 16:
                return {}
            linear("lm_head", hidden, geometry.vocab, bpw)
    for layer in range(geometry.layers):
        prefix = f"model.layers.{layer}."
        dense(prefix + "input_layernorm", hidden)
        dense(prefix + "post_attention_layernorm", hidden)
        if geometry.architecture == "qwen3":
            dense(prefix + "self_attn.q_norm", geometry.head_dim)
            dense(prefix + "self_attn.k_norm", geometry.head_dim)
        linear(prefix + "self_attn.q_proj", hidden, query)
        linear(prefix + "self_attn.k_proj", hidden, kv)
        linear(prefix + "self_attn.v_proj", hidden, kv)
        linear(prefix + "self_attn.o_proj", query, hidden)
        linear(prefix + "mlp.gate_proj", hidden, intermediate)
        linear(prefix + "mlp.up_proj", hidden, intermediate)
        linear(prefix + "mlp.down_proj", intermediate, hidden)
    return expected


def layout(model: Variant) -> Layout | None:
    """Return no layout for malformed, unsupported or incomplete observations."""
    if model.format != "safetensors" or not _files(model):
        return None
    validate_options(model.metadata)
    facts = dict(model.metadata)
    geometry = _geometry(model, facts)
    if not geometry:
        return None
    bits = None
    if "quant_method" in facts:
        rate = facts.get("quant_bits")
        if (
            facts["quant_method"] != "exl3"
            or not isinstance(rate, int | float)
            or rate not in range(2, 9)
        ):
            return None
        bits = int(rate)
    elif "quant_bits" in facts or any(f.name == "quantization_config.json" for f in model.files):
        return None
    expected = _shapes(geometry, facts, bits)
    observed = {k[7:]: v for k, v in facts.items() if k.startswith("tensor.")}
    if (
        not expected
        or observed != expected
        or expected.keys() != set(model.tensors)
        or len(expected) != len(model.tensors)
        or set(model.quantization) != {value.partition(":")[0] for value in expected.values()}
    ):
        return None
    # Every accepted physical element is F16, BF16 or I16. Exclude headers and support files.
    size = sum(2 * math.prod(map(int, value.split(":")[1:])) for value in expected.values())
    if size >= sum(f.size for f in model.files if f.name.endswith(".safetensors")):
        return None
    return Layout(geometry, size, bits)
