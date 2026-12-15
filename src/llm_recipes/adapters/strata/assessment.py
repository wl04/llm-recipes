"""Compatibility and placement for one Strata HIP service."""

import re
from pathlib import Path

from llm_recipes.application.models import Variant
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Allocation, Demand, Device
from llm_recipes.domain.compatibility import Check
from llm_recipes.domain.contracts import Options, validate_options

from .conversion import Conversion, PackLayout, pack_layout
from .mtp import PINS

_TYPES = {
    "F32",
    "F16",
    "BF16",
    "Q8_0",
    "Q6_K",
    "Q5_K",
    "Q4_K",
    "Q3_K",
    "Q2_K",
    "IQ3_XXS",
    "IQ4_XS",
    "IQ4_NL",
    "IQ3_S",
}
_GIB = 1 << 30


def _number(model: Variant, suffix: str) -> int | None:
    value = dict(model.metadata).get(f"qwen4exp.{suffix}")
    return value if type(value) is int and 0 < value <= 1 << 24 else None


def _kv(model: Variant) -> int | None:
    blocks = _number(model, "block_count")
    hidden = _number(model, "embedding_length")
    heads = _number(model, "attention.head_count")
    kv = _number(model, "attention.head_count_kv")
    if (
        not blocks
        or blocks > 512
        or not hidden
        or not heads
        or not kv
        or hidden % heads
        or heads % kv
        or any(".ssm_" in name for name in model.tensors)
    ):
        return None
    return 2 * blocks * (hidden // heads) * kv


def _layout(model: Variant, layout: PackLayout | None) -> bool | None:
    if not _number(model, "block_count") or not _number(model, "expert_count") or not model.tensors:
        return None
    if layout is None:
        return False
    ple = dict(model.metadata).get("strata.ple_shard")
    if ple is None:
        return True if len(model.files) == 1 else None
    return type(ple) is int and ple == len(model.files) - 1


PROJECTOR_SOURCE = (
    907543008,
    "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
)


def supports_projector(asset: Variant | PinnedFile | None) -> bool | None:
    if asset is None:
        return None
    if isinstance(asset, Variant):
        if (
            asset.format != "gguf"
            or asset.architecture != "clip"
            or "BF16" not in asset.quantization
            or len(asset.files) != 1
        ):
            return False
        file = asset.files[0]
        return file.name.endswith(".gguf") and (file.size, file.sha256) == PROJECTOR_SOURCE
    return asset.name.endswith(".gguf") and (asset.size, asset.sha256) == PROJECTOR_SOURCE


def _draft(asset: Variant | None) -> bool | None:
    if not asset:
        return None
    validate_options(asset.metadata)
    expected = {"mtp-inventory.json", "mtp-manifest.json", *(f"{t}.bin" for t in asset.tensors)}
    return (
        asset.format == "strata-mtp"
        and asset.architecture == "qwen4exp"
        and asset.quantization == ("BF16",)
        and dict(asset.metadata) == dict(PINS)
        and bool(asset.tensors)
        and len(set(asset.tensors)) == len(asset.tensors)
        and all(re.fullmatch(r"mtp\.[A-Za-z0-9_.-]+", t) for t in asset.tensors)
        and {Path(f.name).name for f in asset.files} == expected
    )


def checks(
    inputs: Inputs,
    context: int,
    settings: Options,
    projector: Variant | PinnedFile | None,
    mtp: Variant | None,
) -> tuple[Check, ...]:
    model = inputs.variant
    validate_options(model.metadata)
    options = dict(settings)
    limit = _number(model, "context_length")
    tokenizer = dict(model.metadata).get("tokenizer.ggml.model")
    layout = pack_layout(model, options["compat_bf16"] is True)
    remedy = "Select a complete Qwen3.8-Flash-Next GGUF variant"
    result = [
        Check("device", len(inputs.devices) == 1, "One HIP device required", "Select one gfx1201"),
        Check("format", model.format == "gguf", "Expected GGUF v3", remedy),
        Check(
            "architecture",
            None if not model.architecture else model.architecture == "qwen4exp",
            "Expected qwen4exp",
            remedy,
        ),
        Check(
            "tensors",
            _layout(model, layout),
            "Expected dense tensors, native experts and final PLE shard",
            remedy,
        ),
        Check(
            "quantization",
            set(model.quantization) <= _TYPES if model.quantization else None,
            "Expected supported dense and native expert types",
            remedy,
        ),
        Check(
            "tokenizer",
            tokenizer == "gpt2" if tokenizer else None,
            "Expected GPT-2 tokenizer",
            remedy,
        ),
        Check(
            "context",
            context <= limit if limit else None,
            "Expected supported context length",
            "Inspect GGUF metadata or reduce the context",
        ),
        Check("cache", True if _kv(model) else None, "Dense int8 cache geometry required", remedy),
    ]
    if options["vision"]:
        result.append(
            Check(
                "vision",
                supports_projector(projector),
                "Pinned BF16 CPU projector required",
                "Register the matching Qwen3.8 projector",
            )
        )
    if options["mtp"]:
        result.append(
            Check(
                "mtp",
                _draft(mtp),
                "Pinned BF16 MTP tensors required",
                "Register the exact MTP source inventory",
            )
        )
    return tuple(result)


def demand(
    inputs: Inputs,
    context: int,
    settings: Options,
    conversions: tuple[Conversion, ...],
    host_bytes: int | None,
) -> Demand:
    model = inputs.variant
    supported = _layout(model, conversions[0].layout) and model.architecture == "qwen4exp"
    kv = _kv(model) if supported else None
    mapped = tuple(f.size for f in model.files)
    # Budget the dense pack plus the entire auto expert cache as a conservative envelope.
    gpu_weights = (conversions[0].size,) if kv else (None,)
    devices = tuple(
        Device(gpu.claim, gpu.vram_bytes, _GIB, _GIB, gpu_weights, kv) for gpu in inputs.devices
    )
    host = Device("host", host_bytes, 2 * _GIB, _GIB, mapped, 0)
    sizes = {c.role: c.size for c in conversions}
    extras: list[Allocation] = []
    options = dict(settings)
    if options["vision"]:
        extras.append(Allocation("host", "vision", sizes.get("projector"), "Q8_0 CPU projector"))
    if options["mtp"]:
        extras.append(
            Allocation(
                devices[0].name,
                "draft",
                sizes.get("mtp"),
                "Q2_0 experts plus 512 MiB dense allowance",
                "calculated",
            )
        )
    retained = sum(sizes.values())
    return Demand(
        context,
        1,
        8,
        "dense" if kv else None,
        (*devices, host),
        ((retained, max(c.scratch for c in conversions)),),
        "Strata v0.2.28: full native GGUF mappings on host, GPU pack and cache budget of one "
        "GGUF footprint plus 64 MiB, 1 GiB buffers per pool; estimates, not measurements",
        tuple(extras),
        settings=settings,
    )
