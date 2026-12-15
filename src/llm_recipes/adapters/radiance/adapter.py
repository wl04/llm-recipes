"""Resolve one verified local RAD file for the pinned text-only Radiance server."""

import re
from dataclasses import dataclass, replace
from typing import Final

from llm_recipes.application.contracts import Setting
from llm_recipes.application.models import Variant
from llm_recipes.application.preparation.assessment import Assessment, Inputs
from llm_recipes.domain.compatibility import Check
from llm_recipes.domain.contracts import Options, Problem, Reason

from .assessment import demand, projection
from .release import build

# StillDeadcode/qwen4-35b-a3b-iqr-v4, revision d9d4be884da6da7b7b80cdc77fd3de6c38202bee.
MODEL_PIN: Final = (
    43_512_446_976,
    "22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43",
)
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,155}\.rad")
_SERVED_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_PREFIX = ("/runtime/start", "--model", "/model", "radiance")
_MIN_CONTEXT = 1024
_MAX_CONTEXT = 266240
_STEP = 256
SETTINGS: tuple[Setting, ...] = (
    Setting(
        "context",
        "Context",
        "int",
        _MAX_CONTEXT,
        "Maximum tokens in one i8 KV slot. Qwen4 35B-A3B IQ4R v4 only; text, no draft, "
        "disk n-grams, batch limit 2048 tokens.",
        ("capacity", "restart", "verification"),
        "tokens",
        _MIN_CONTEXT,
        _MAX_CONTEXT,
        multiple_of=_STEP,
    ),
)


@dataclass(frozen=True, slots=True)
class Plan:
    """Mount the verified file read-only at /model/<basename> and provide private /tmp."""

    assessment: Assessment
    conversions: tuple[()]
    argv: tuple[str, ...]
    model_id: str
    port: int = 8090


def valid_command(argv: tuple[str, ...]) -> bool:
    """Check command syntax only. Admission must also bind the exact approved file and settings."""
    if len(argv) != 7 or argv[:4] != _PREFIX or not all(type(arg) is str for arg in argv):
        return False
    context, name, served_id = argv[4:]
    return (
        re.fullmatch(r"[1-9][0-9]{3,5}", context) is not None
        and _MIN_CONTEXT <= int(context) <= _MAX_CONTEXT
        and int(context) % _STEP == 0
        and _BASENAME.fullmatch(name) is not None
        and _SERVED_ID.fullmatch(served_id) is not None
    )


def _pinned(variant: Variant) -> bool | None:
    if not variant.files:
        return None
    if len(variant.files) != 1 or variant != Variant("rad", None, (), (), variant.files):
        return False
    (file,) = variant.files
    return (
        _BASENAME.fullmatch(file.name) is not None
        and type(file.size) is int
        and (file.size, file.sha256) == MODEL_PIN
    )


def _context(settings: Options) -> int:
    value = dict(settings)["context"]
    if type(value) is not int:
        raise Problem(Reason.INVALID, "Expected an integer Radiance context")
    return value


def resolve(
    inputs: Inputs,
    overrides: Options = (),
    *,
    draft: Variant | None = None,
    host_bytes: int | None = None,
    served_id: str = "local-model",
) -> Plan:
    """Assess verified observations. Any assessment blocker forbids launch."""
    build(inputs.bundle)
    if not _SERVED_ID.fullmatch(served_id):
        raise Problem(Reason.INVALID, "Invalid Radiance API model identifier")
    checks = (
        Check(
            "model",
            _pinned(inputs.variant),
            "Expected one verified Qwen4 35B-A3B IQ4R v4 .rad file",
            "Register the exact local file by size and SHA256",
        ),
        Check(
            "device",
            len(inputs.devices) == 1 and inputs.devices[0].vram_bytes > 0,
            "Radiance requires one device with known dedicated VRAM",
            "Select one gfx1201 device",
        ),
        Check("draft", draft is None, "Only text without drafting is supported", "Remove draft"),
    )
    supported = (
        all(c.supported for c in checks) and inputs.devices[0].gfx == inputs.bundle.architecture
    )
    if type(host_bytes) is int and host_bytes == 0:
        host_bytes = None
    assessment = inputs.selection(SETTINGS).assess(
        overrides,
        lambda options: demand(inputs, options, _context(options), host_bytes, supported),
        lambda _: checks,
    )
    if assessment.compatibility.blockers:
        return Plan(assessment, (), (), served_id)
    context = _context(assessment.configuration.effective)
    assessment = replace(assessment, estimate=projection(assessment.estimate, context))
    argv = (*_PREFIX, str(context), inputs.variant.files[0].name, served_id)
    return Plan(assessment, (), argv, served_id)
