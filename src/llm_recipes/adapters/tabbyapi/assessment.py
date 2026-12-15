"""Native model, draft and single-device placement evidence."""

from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Allocation, Demand, Device
from llm_recipes.domain.compatibility import Check
from llm_recipes.domain.contracts import Options, Problem, Reason

from .conversion import Conversion
from .layout import Layout

_GIB = 1 << 30


def checks(
    inputs: Inputs,
    context: int,
    model: Layout | None,
    draft: Layout | None,
    *,
    drafting: bool,
    missing_draft: bool,
) -> tuple[Check, ...]:
    remedy = "Select complete dense Qwen3 or Llama EXL3 shards, config and tokenizer"
    native = model is not None and model.bits is not None
    known = inputs.variant.architecture and inputs.variant.metadata and inputs.variant.tensors
    result = [
        Check(
            "device",
            len(inputs.devices) == 1 and inputs.devices[0].gfx == "gfx1201",
            "Expected one gfx1201 device",
            "Select the discrete GPU",
        ),
        Check("format", inputs.variant.format == "safetensors", "Expected safetensors", remedy),
        Check("EXL3", native if known else None, "Incomplete or incompatible EXL3 layout", remedy),
        Check(
            "context",
            context <= model.geometry.context if model else None,
            "Expected a supported context",
            "Check the model limit or reduce context",
        ),
    ]
    if drafting:
        matches = (
            draft is not None
            and model is not None
            and draft.geometry.architecture == model.geometry.architecture
            and draft.geometry.tokenizer == model.geometry.tokenizer
            and draft.geometry.vocab == model.geometry.vocab
            and context <= draft.geometry.context
        )
        result.append(
            Check(
                "draft",
                None if missing_draft else matches,
                "Expected a matching EXL3 or unquantized F16/BF16 draft",
                "Match the architecture, context and tokenizer or disable drafting",
                preparation=matches and draft is not None and draft.bits is None,
            )
        )
    return tuple(result)


def _draft_bytes(draft: Layout, bits: int) -> int:
    if draft.bits is not None:
        return draft.weight_bytes
    # Replace the seven F16 projections with trellises and two F16 vectors per matrix.
    # Keep embedding, norms and any output head at source precision as an upper estimate.
    g = draft.geometry
    attention = 2 * g.head_dim * (g.heads + g.kv_heads)
    elements = g.layers * g.hidden * (attention + 3 * g.intermediate)
    vectors = g.layers * (attention + 7 * g.hidden + 3 * g.intermediate)
    return draft.weight_bytes - 2 * elements + elements * bits // 8 + 2 * vectors


def demand(
    inputs: Inputs,
    settings: Options,
    host_bytes: int | None,
    model: Layout | None,
    draft: Layout | None,
    conversions: tuple[Conversion, ...],
) -> Demand:
    values = dict(settings)
    context, cache_bits, draft_bits = values["context"], values["cache_bits"], values["draft_bits"]
    if type(context) is not int or type(cache_bits) is not int or type(draft_bits) is not int:
        raise Problem(Reason.INVALID, "Expected integer TabbyAPI resource settings")
    kv = model.geometry.kv_elements if model else None
    extras: list[Allocation] = []
    mapped = model.weight_bytes if model else None
    if draft and kv and mapped is not None:
        kv += draft.geometry.kv_elements
        size = _draft_bytes(draft, draft_bits)
        mapped += size
        extras.append(
            Allocation(
                inputs.devices[0].claim,
                "draft",
                size,
                "EXL3 draft projections, scales and dense tensors",
                "calculated",
            )
        )
    gpu = tuple(
        Device(d.claim, d.vram_bytes, _GIB, _GIB, (model.weight_bytes if model else None,), kv)
        for d in inputs.devices
    )
    host = Device("host", host_bytes, 2 * _GIB, _GIB, (mapped,), 0)
    return Demand(
        context,
        1,
        cache_bits,
        "dense" if kv else None,
        (*gpu, host),
        tuple((c.size, c.scratch) for c in conversions),
        "TabbyAPI v1.6.7: dense EXL3 tensors mapped on host and resident on GPU; "
        "one KV slot including any draft; projected 1 GiB buffers per pool. "
        "Draft conversion budgets source size plus 64 MiB and twice that for work space.",
        tuple(extras),
        settings=settings,
    )
