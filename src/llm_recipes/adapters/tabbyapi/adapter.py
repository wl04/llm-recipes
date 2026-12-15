"""Resolve one TabbyAPI text service without scheduling any GPU or filesystem work."""

from dataclasses import dataclass, replace

from llm_recipes.application.models import Variant
from llm_recipes.application.preparation.assessment import Assessment, Inputs
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.settings import resolve as effective_settings

from .assessment import checks, demand
from .commands import SETTINGS, START, valid_command
from .conversion import Conversion, conversion
from .layout import layout
from .release import build


@dataclass(frozen=True, slots=True)
class Plan:
    assessment: Assessment
    conversions: tuple[Conversion, ...]
    argv: tuple[str, ...]
    model_id: str
    port: int = 8000


def resolve(
    inputs: Inputs,
    overrides: Options = (),
    *,
    draft: Variant | None = None,
    host_bytes: int | None = None,
    served_id: str = "local-model",
) -> Plan:
    """Bind native or converted draft inputs. Assessment blockers forbid execution."""
    build(inputs.bundle)
    settings = effective_settings(SETTINGS, overrides)
    values = dict(settings)
    context = values["context"]
    drafting = values["draft"] is True
    argv = (
        *START,
        str(context),
        "draft" if drafting else "plain",
        str(values["cache_bits"]),
        served_id,
    )
    if type(context) is not int or not valid_command(argv):
        raise Problem(Reason.INVALID, "Invalid TabbyAPI settings or served model identifier")
    model = layout(inputs.variant)
    asset = layout(draft) if drafting and draft else None
    constraints = checks(
        inputs, context, model, asset, drafting=drafting, missing_draft=draft is None
    )
    supported = all(check.supported for check in constraints)
    conversions: tuple[Conversion, ...] = ()
    if supported and draft and asset and asset.bits is None:
        conversions = (conversion(inputs.bundle, draft, "draft", settings),)
    assessment = inputs.selection(SETTINGS).assess(
        overrides,
        lambda effective: demand(
            inputs, effective, host_bytes, model if supported else None, asset, conversions
        ),
        lambda _: constraints,
    )
    allocations = tuple(
        replace(item, confidence="calculated") if item.component == "buffers" else item
        for item in assessment.estimate.allocations
    )
    estimate = replace(assessment.estimate, allocations=allocations)
    return Plan(replace(assessment, estimate=estimate), conversions, argv, served_id)
