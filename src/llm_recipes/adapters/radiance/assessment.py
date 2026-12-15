"""Planning allowances for the reviewed Qwen4 IQ4R v4 file, not general RAD metadata."""

from dataclasses import replace

from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Allocation, Demand, Device, Estimate, Fit
from llm_recipes.domain.contracts import Options

_GIB = 1 << 30
# Qwen/Qwen4-35B-A3B text_config: charge full KV and indexer pairs on all 40 layers,
# including the 30 linear layers. Reserve their FP32 recurrent matrices separately.
_KV_PER_TOKEN = 40 * 2 * 2 * 256
_INDEXER_PER_TOKEN = 40 * 2 * 1 * 128
_RECURRENT = 30 * 32 * 128 * 128 * 4
_SOURCE = (
    "Radiance v2.9.0 planning allowances: Qwen/Qwen4-35B-A3B text_config and "
    "StillDeadcode/qwen4-35b-a3b-iqr-v4@d9d4be884da6da7b7b80cdc77fd3de6c38202bee"
)


def demand(
    inputs: Inputs, settings: Options, context: int, host_bytes: int | None, supported: bool
) -> Demand:
    if not supported:
        unknown = tuple(
            Device(gpu.claim, gpu.vram_bytes, None, None, (None,), None) for gpu in inputs.devices
        )
        host = Device("host", host_bytes, None, None, (None,), None)
        return Demand(
            context,
            1,
            8,
            None,
            (*unknown, host),
            ((None,),),
            "Unverified Radiance selection; no placement evidence",
            settings=settings,
        )

    (gpu,) = inputs.devices
    (model,) = inputs.variant.files
    extras = (
        Allocation(gpu.claim, "indexer", context * _INDEXER_PER_TOKEN, _SOURCE, "calculated"),
        Allocation(
            gpu.claim,
            "scales",
            context * (_KV_PER_TOKEN + _INDEXER_PER_TOKEN) // 8,
            _SOURCE,
            "calculated",
        ),
        Allocation(gpu.claim, "recurrent", _RECURRENT, _SOURCE, "calculated"),
    )
    return Demand(
        context,
        1,
        8,
        "dense",
        (
            Device(gpu.claim, gpu.vram_bytes, _GIB, 2 * _GIB, (22 * _GIB,), _KV_PER_TOKEN),
            Device("host", host_bytes, 2 * _GIB, _GIB, (model.size,), 0),
        ),
        (),
        _SOURCE,
        extras,
        settings=settings,
    )


def projection(estimate: Estimate, context: int) -> Estimate:
    """Treat the dense calculation as an allowance, not evidence of a dense cache or fit."""
    assumptions = (
        _SOURCE,
        "~21.5 GiB GPU weights rounded up to 22 GiB; 19.07 GiB n-grams streamed from disk. "
        "Budget the full file mapping on host, without a staging copy.",
        f"One slot of {context} tokens: dense-equivalent hybrid projection over all 40 layers. "
        "Allow i8 KV and indexer pairs, 1/8 extra for scales, FP32 state for 30 linear layers.",
        "Allow 2 GiB GPU and 1 GiB host buffers, plus 1 GiB GPU and 2 GiB host safety margins.",
    )
    warning = "Radiance hybrid cache and runtime allocations are projections, not measured fit."
    return replace(
        estimate,
        allocations=tuple(
            replace(a, confidence="calculated") if a.confidence == "exact" else a
            for a in estimate.allocations
        ),
        fit=Fit.UNKNOWN if estimate.blockers else Fit.WARNING,
        assumptions=assumptions,
        warnings=(*estimate.warnings, warning),
    )
