"""Bind draft quantization to its exact source inventory and reviewed release."""

from dataclasses import asdict, dataclass

from llm_recipes.application.models import ModelFile, Variant, local_identity
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Options, Problem, Reason, digest, validate_options
from llm_recipes.domain.settings import resolve

from .commands import CONVERT, SETTINGS, valid_command
from .layout import Geometry, layout
from .release import build


@dataclass(frozen=True, slots=True)
class Conversion:
    role: str
    key: str
    files: tuple[ModelFile, ...]
    argv: tuple[str, ...]
    outputs: tuple[str, ...]
    settings: Options
    size: int
    scratch: int
    geometry: Geometry


def conversion(bundle: Bundle, variant: Variant, role: str, settings: Options) -> Conversion:
    """Accept effective profile settings or the conversion's own persisted settings."""
    build(bundle)
    validate_options(settings)
    if {key for key, _ in settings} == {"draft_bits"}:
        settings = (*settings, ("draft", True))
    values = dict(resolve(SETTINGS, settings))
    source = layout(variant)
    if role != "draft" or not values["draft"] or source is None or source.bits is not None:
        raise Problem(Reason.UNSUPPORTED, "Expected a complete unquantized Qwen3 or Llama draft")
    bits = values["draft_bits"]
    argv = (*CONVERT, str(bits))
    if not valid_command(argv):
        raise Problem(Reason.INVALID, "Invalid ExLlamaV3 conversion settings")
    files = sorted((f.name, f.sha256 or local_identity(asdict(f)), f.size) for f in variant.files)
    key = digest(("tabbyapi-draft-v1", bundle.sha256, files, argv))
    # Reserve an uncompressed output envelope plus metadata and two source-size work copies.
    size = sum(f.size for f in variant.files) + (64 << 20)
    return Conversion(
        role,
        key,
        variant.files,
        argv,
        ("draft",),
        (("draft_bits", bits),),
        size,
        2 * size,
        source.geometry,
    )
