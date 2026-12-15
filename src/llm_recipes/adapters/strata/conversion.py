"""Bind each conversion only to its own immutable sources and native options."""

import re
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.application.runtimes.bundles import Bundle, check_sha256
from llm_recipes.domain.contracts import Options, Problem, Reason, digest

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


@dataclass(frozen=True, slots=True)
class Conversion:
    """Mount input basenames under /model; outputs are required paths below /output."""

    role: str
    key: str
    files: tuple[ModelFile, ...]
    argv: tuple[str, ...]
    outputs: tuple[str, ...]
    settings: Options
    size: int
    scratch: int


def _conversion(
    bundle: Bundle,
    variant: Variant,
    tokens: tuple[str, ...],
    settings: Options,
    outputs: tuple[str, ...],
    size: int,
    scratch: int,
) -> Conversion:
    names = [Path(file.name).name for file in variant.files]
    if not names or len(set(names)) != len(names):
        raise Problem(Reason.INVALID, "Expected distinct Strata source basenames")
    for name, file in zip(names, variant.files, strict=True):
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,254}", name)
            or type(file.size) is not int
            or not 0 < file.size < 2**63
        ):
            raise Problem(Reason.INVALID, "Invalid Strata source file")
        check_sha256(file.sha256)
    argv = ("/runtime/convert", "--model", "/model", "--output", "/output", *tokens)
    sources = [(Path(f.name).name, f.sha256, f.size) for f in variant.files]
    key = digest(
        ("strata-v1", bundle.sha256, bundle.architecture, sources, argv, settings, outputs)
    )
    return Conversion(tokens[0], key, variant.files, argv, outputs, settings, size, scratch)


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
    )


def projector_conversion(bundle: Bundle, variant: Variant) -> Conversion:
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
