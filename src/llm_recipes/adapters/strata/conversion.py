"""Bind each conversion only to its own immutable sources and native options."""

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NamedTuple

from llm_recipes.application.models import ModelFile, Variant, local_identity
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.runtimes.bundles import Bundle, check_sha256
from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar, digest

from .mtp import PINS

PROJECTOR_SIZE = 616703328
PROJECTOR_SHA256 = "6cbb8943b156bed0aca85a48a2d33f1c820885c5787447b0c37985f54809b0fe"
Q2_EXPERT_BYTES = 512 * 3 * (2560 * 640 * 18 // 64)
_PACK = (
    "pack/native_experts.txt",
    "pack/index.txt",
    "pack/dense.bin",
    "pack/conversions.json",
    "pack/tokenizer/chat_template.jinja",
    "pack/tokenizer/vocab.json",
    "pack/tokenizer/tokenizer.json",
)
_MTP = ("mtp/experts.bin", "mtp/dense.bin", "mtp/dense.txt", "mtp/draft_vocab.bin")

# Strata v0.2.28 standalone pack kinds. Unlisted roles retain the GGUF representation.
_FLOAT_KINDS = {0: 2, 1: 5, 30: 4}
_QUANTIZED = {8, 10, 11, 12, 13, 14, 18, 20, 21, 23}
_BF16_ROLES = {
    "ffn_gate_inp.weight",
    "ffn_gate_inp_shexp.weight",
    "hc_attn_down.weight",
    "hc_attn_up.weight",
    "hc_attn_inject.weight",
    "hc_ffn_down.weight",
    "hc_ffn_up.weight",
    "hc_ffn_inject.weight",
    "output_hc_down.weight",
    "output_hc_up.weight",
    "indexer.k_proj.weight",
    "indexer.q_proj.weight",
    "ssm_alpha.weight",
    "ssm_beta.weight",
    "ple_key.weight",
    "ple_value.weight",
}
_F32_ROLES = {
    "attn_q_norm.weight",
    "attn_k_norm.weight",
    "hc_attn_norm.weight",
    "hc_ffn_norm.weight",
    "output_hc_norm.weight",
    "indexer.q_norm.weight",
    "indexer.k_norm.weight",
    "ple_norm_conv.weight",
    "ple_norm_key.weight",
    "ple_norm_query.weight",
    "ssm_conv1d.weight",
    "ssm_norm.weight",
    "ssm_a",
    "ssm_dt.bias",
}


class DenseTensor(NamedTuple):
    name: str
    kind: int
    shape: tuple[int, ...]


class ExpertTensor(NamedTuple):
    shard: str
    kind: int
    offset: int
    length: int
    shape: tuple[int, int, int]


class PackLayout(NamedTuple):
    dense: tuple[DenseTensor, ...]
    expert_count: int
    layers: tuple[tuple[ExpertTensor, ExpertTensor, ExpertTensor], ...]


def _dense_kind(name: str, dtype: int, compat: bool) -> int | None:
    if dtype not in _FLOAT_KINDS and dtype not in _QUANTIZED:
        return None
    if name == "blk.1.ple_key.weight" and dtype in {8, 18, 23}:
        return 0
    role = re.sub(r"^blk\.[0-9]+\.", "", name)
    if role in _BF16_ROLES:
        return 4 if compat or dtype in {0, 30} else None
    if role in _F32_ROLES:
        return 2 if compat or dtype in _FLOAT_KINDS else None
    if role == "ple_conv1d.weight":
        if dtype == 0:
            return 3
        return 5 if compat or dtype == 1 else None
    return _FLOAT_KINDS.get(dtype, 0)


def _dense_tensors(
    names: set[str], facts: dict[str, Scalar], compat: bool
) -> tuple[DenseTensor, ...] | None:
    dense = []
    for name in sorted(names):
        value = facts.get(f"strata.dense.{name}")
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{1,10}(?::[1-9][0-9]{0,19}){1,3}", value
        ):
            return None
        dtype, *shape = map(int, value.split(":"))
        kind = _dense_kind(name, dtype, compat)
        if kind is None:
            return None
        dense.append(DenseTensor(name, kind, tuple(shape)))
    return tuple(dense)


def _dense_prefix(shapes: dict[str, tuple[int, ...]], blocks: int, width: int) -> bool:
    for layer in range(blocks):
        gate = shapes.get(f"blk.{layer}.ffn_gate.weight", ())
        if (
            len(gate) != 2
            or gate[0] != width
            or shapes.get(f"blk.{layer}.ffn_up.weight") != gate
            or shapes.get(f"blk.{layer}.ffn_down.weight") != gate[::-1]
        ):
            return False
    return True


def _expert_tensor(files: tuple[ModelFile, ...], span: Scalar, count: int) -> ExpertTensor | None:
    if not isinstance(span, str) or not re.fullmatch(r"(?:[0-9]{1,20}:){6}[0-9]{1,20}", span):
        return None
    shard, kind, offset, length, ne0, ne1, ne2 = map(int, span.split(":"))
    if (
        shard >= len(files)
        or (kind not in _FLOAT_KINDS and kind not in _QUANTIZED)
        or not length
        or length % count
        or offset + length > files[shard].size
        or not ne0
        or not ne1
        or ne2 != count
    ):
        return None
    return ExpertTensor(Path(files[shard].name).name, kind, offset, length, (ne0, ne1, ne2))


def pack_layout(model: Variant, compat: bool) -> PackLayout | None:
    """Separate trunk rows from PLE and the gate/up/down spans measured in the GGUF."""
    facts = dict(model.metadata)
    blocks = facts.get("qwen4exp.block_count")
    count = facts.get("qwen4exp.expert_count")
    draft = facts.get("qwen4exp.nextn_predict_layers", 0)
    names = set(model.tensors)
    if (
        type(blocks) is not int
        or not 0 < blocks <= 512
        or type(count) is not int
        or count <= 0
        or type(draft) is not int
        or draft != 0
        or len(names) != len(model.tensors)
        or not {"token_embd.weight", "output_norm.weight", "per_layer_token_embd.weight"} <= names
    ):
        return None
    routers = {name for name in names if name.endswith(".ffn_gate_inp.weight")}
    if not 0 < len(routers) <= blocks:
        return None
    # The expert index counts routing blocks from zero, after any dense prefix.
    routed = range(blocks - len(routers), blocks)
    if routers != {f"blk.{i}.ffn_gate_inp.weight" for i in routed}:
        return None
    experts = {n for n in names if n.startswith("blk.") and n.endswith("_exps.weight")}
    if len(experts) != 3 * len(routers):
        return None
    dense = _dense_tensors(names - experts - {"per_layer_token_embd.weight"}, facts, compat)
    if not dense:
        return None
    shapes = {tensor.name: tensor.shape for tensor in dense}
    width = shapes[f"blk.{routed.start}.ffn_gate_inp.weight"][0]
    if not _dense_prefix(shapes, routed.start, width):
        return None
    layers = []
    for layer in routed:
        if shapes[f"blk.{layer}.ffn_gate_inp.weight"] != (width, count):
            return None
        roles = []
        for role in ("gate", "up", "down"):
            name = f"blk.{layer}.ffn_{role}_exps.weight"
            tensor = _expert_tensor(model.files, facts.get(f"strata.expert.{name}"), count)
            if name not in experts or tensor is None:
                return None
            roles.append(tensor)
        gate, up, down = roles
        if (
            gate.kind != up.kind
            or gate.length != up.length
            or gate.shape != up.shape
            or gate.shape[0] != width
            or down.shape != (gate.shape[1], width, count)
        ):
            return None
        layers.append((gate, up, down))
    return PackLayout(dense, count, tuple(layers))


@dataclass(frozen=True, slots=True)
class Conversion:
    """Mount input basenames under /model; outputs are required paths below /output."""

    role: str
    key: str
    files: tuple[ModelFile | PinnedFile, ...]
    argv: tuple[str, ...]
    outputs: tuple[str, ...]
    settings: Options
    size: int
    scratch: int
    layout: PackLayout | None = None


def _conversion(
    bundle: Bundle,
    variant: Variant | PinnedFile,
    tokens: tuple[str, ...],
    settings: Options,
    outputs: tuple[str, ...],
    size: int,
    scratch: int,
    layout: PackLayout | None = None,
) -> Conversion:
    files: tuple[ModelFile | PinnedFile, ...]
    files = variant.files if isinstance(variant, Variant) else (variant,)
    names = [Path(file.name).name for file in files]
    if not names or len(set(names)) != len(names):
        raise Problem(Reason.INVALID, "Expected distinct Strata source basenames")
    for file in files:
        name = Path(file.name).name
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,254}", name)
            or type(file.size) is not int
            or not 0 < file.size < 2**63
        ):
            raise Problem(Reason.INVALID, "Invalid Strata source file")
        if file.sha256 or isinstance(file, PinnedFile):
            check_sha256(file.sha256)
    argv = ("/runtime/convert", "--model", "/model", "--output", "/output", *tokens)
    sources = [(Path(f.name).name, f.sha256 or local_identity(asdict(f)), f.size) for f in files]
    identity = ("strata-v1", bundle.sha256, bundle.architecture, sources, argv, settings, outputs)
    key = digest((*identity, layout) if tokens[0] == "pack" else identity)
    return Conversion(tokens[0], key, files, argv, outputs, settings, size, scratch, layout)


def pack(bundle: Bundle, variant: Variant, compat_bf16: bool) -> Conversion:
    names = [Path(f.name).name for f in variant.files]
    if variant.format == "gguf" and names:
        first = re.fullmatch(r"(.+)-\d{5}-of-\d{5}\.gguf", names[0])
        if any(name == "projector.gguf" or not name.endswith(".gguf") for name in names):
            raise Problem(Reason.INVALID, "Expected only native GGUF sources")
        if (first or len(names) > 1) and (
            not first
            or any(
                name != f"{first[1]}-{i:05}-of-{len(names):05}.gguf"
                for i, name in enumerate(names, 1)
            )
        ):
            raise Problem(Reason.INVALID, "Expected complete GGUF shards in split order")
    # Budget a standalone dense copy plus tokenizer/index space; native experts stay in GGUF.
    size = sum(f.size for f in variant.files) + (64 << 20)
    return _conversion(
        bundle,
        variant,
        ("pack", "bf16" if compat_bf16 else "native"),
        (("compat_bf16", compat_bf16),),
        _PACK + (("pack/compat-bf16.json",) if compat_bf16 else ()),
        size,
        size,
        pack_layout(variant, compat_bf16),
    )


def projector_conversion(bundle: Bundle, variant: Variant | PinnedFile) -> Conversion:
    return _conversion(
        bundle,
        variant,
        ("projector",),
        (("quantization", "Q8_0"), ("sha256", PROJECTOR_SHA256)),
        ("projector.gguf",),
        PROJECTOR_SIZE,
        PROJECTOR_SIZE,
    )


def draft_conversion(bundle: Bundle, variant: Variant) -> Conversion:
    # Reserve a BF16 staging copy and an intermediate GGUF beside the runtime output.
    size = Q2_EXPERT_BYTES + (512 << 20)
    return _conversion(
        bundle,
        variant,
        ("mtp",),
        (*PINS, ("expert_quantization", "q2_0"), ("draft_vocabulary", "draft_vocab.bin")),
        _MTP,
        size,
        sum(f.size for f in variant.files) + size,
    )
