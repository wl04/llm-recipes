"""Translate one verified Strata selection into immutable, reviewable commands."""

import re
from dataclasses import dataclass, replace

from llm_recipes.application.contracts import Setting
from llm_recipes.application.models import Variant
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.preparation.assessment import Assessment, Inputs
from llm_recipes.domain.capacity import Demand
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.settings import resolve as effective_settings

from .assessment import checks, demand
from .conversion import Conversion, draft_conversion, pack, projector_conversion
from .release import build

SETTINGS = (
    Setting(
        "context",
        "Context",
        "int",
        8192,
        "Maximum tokens in the single int8 KV slot, in multiples of 256.",
        ("capacity", "restart", "verification"),
        "tokens",
        1024,
        131072,
        multiple_of=256,
    ),
    Setting(
        "vision",
        "CPU vision",
        "bool",
        False,
        "Quantize the matching BF16 projector to Q8_0 and run vision on the CPU.",
        ("projector", "capacity", "restart", "verification"),
    ),
    Setting(
        "mtp",
        "MTP drafting",
        "bool",
        False,
        "Convert the pinned BF16 draft tensors to a Q2_0 expert runtime.",
        ("mtp", "capacity", "restart", "verification"),
    ),
    Setting(
        "compat_bf16",
        "BF16 compatibility",
        "bool",
        True,
        "Enable the Strata packer's BF16 compatibility conversion.",
        ("pack", "capacity", "restart", "verification"),
        advanced=True,
    ),
)


@dataclass(frozen=True, slots=True)
class Plan:
    """Serve all conversion outputs and the original pack sources together under /model."""

    assessment: Assessment
    conversions: tuple[Conversion, ...]
    argv: tuple[str, ...]
    model_id: str
    port: int = 8000


def resolve(
    inputs: Inputs,
    overrides: Options = (),
    *,
    projector: Variant | PinnedFile | None = None,
    mtp: Variant | None = None,
    host_bytes: int | None = None,
    served_id: str = "local-model",
) -> Plan:
    """Describe the complete selection. Assessment blockers forbid executing its commands."""
    build(inputs.bundle)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", served_id):
        raise Problem(Reason.INVALID, "Invalid Strata API model identifier")
    settings = effective_settings(SETTINGS, overrides)
    values = dict(settings)
    context = values["context"]
    if type(context) is not int:
        raise Problem(Reason.INVALID, "Expected an integer context")
    conversions: tuple[Conversion, ...] = (
        pack(inputs.bundle, inputs.variant, values["compat_bf16"] is True),
    )
    if values["vision"] and projector:
        conversions += (projector_conversion(inputs.bundle, projector),)
    if values["mtp"] and mtp:
        conversions += (draft_conversion(inputs.bundle, mtp),)
    constraints = checks(inputs, context, settings, projector, mtp)

    def placement(effective: Options) -> Demand:
        request = demand(inputs, context, effective, conversions, host_bytes)
        if all(check.supported for check in constraints):
            return request
        return replace(request, layout=None)

    assessment = inputs.selection(SETTINGS).assess(overrides, placement, lambda _: constraints)
    # The domain treats fixed reservations as exact; Strata's buffer budget is a projection.
    allocations = tuple(
        replace(item, confidence="calculated") if item.component == "buffers" else item
        for item in assessment.estimate.allocations
    )
    assessment = replace(assessment, estimate=replace(assessment.estimate, allocations=allocations))
    argv = (
        "/runtime/start",
        "--model",
        "/model",
        str(context),
        "vision" if values["vision"] else "text",
        "mtp" if values["mtp"] else "plain",
        served_id,
    )
    return Plan(assessment, conversions, argv, served_id)
