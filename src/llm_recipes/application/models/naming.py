"""Model presentation from observed labels and original source names."""

import re
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.application.models import Scan, Variant
from llm_recipes.domain.contracts import Problem, Reason

MAX_DISPLAY_NAME = 120
_SHARD = re.compile(r"-\d{5}-of-\d{5}$", re.IGNORECASE)
_QUANT = re.compile(
    r"(?:^|[-_. ])((?:UD[-_])?(?:(?:IQ|TQ|Q)\d+(?:_[A-Z0-9]+)*|B?F(?:16|32)"
    r"|MXFP4(?:_MOE)?))$",
    re.IGNORECASE,
)
_GENERIC = {"gguf", "model", "models", "weights", "pytorch model"}
_MODEL_SUFFIXES = {".gguf", ".safetensors", ".rad", ".bin", ".json"}


def reported_text(value: object) -> str | None:
    if not isinstance(value, str) or not value.isprintable():
        return None
    text = value.strip()
    return text if 0 < len(text) <= MAX_DISPLAY_NAME else None


def display_name(value: object) -> str:
    name = reported_text(value)
    if name is None:
        raise Problem(
            Reason.INVALID, f"Enter a printable display name (1-{MAX_DISPLAY_NAME} characters)"
        )
    return name


@dataclass(frozen=True, slots=True)
class Reported:
    title: str | None = None
    preparer: str | None = None


@dataclass(frozen=True, slots=True)
class VariantName:
    name: str
    preparer: str | None = None


def registered_variant_name(presentation: object, key: str, fallback: str) -> VariantName:
    if presentation is None:
        return VariantName(fallback)
    if isinstance(presentation, dict) and isinstance(value := presentation.get(key), dict):
        name, preparer = value.get("name"), value.get("preparer")
        if isinstance(name, str) and (preparer is None or isinstance(preparer, str)):
            return VariantName(name, preparer)
    raise Problem(Reason.INVALID, "Invalid variant presentation", key)


@dataclass(frozen=True, slots=True)
class CandidateName:
    title: str | None
    fallback: str | None
    variant: VariantName


def _parts(stem: str) -> tuple[str | None, str | None]:
    stem = _SHARD.sub("", stem)
    quant = _QUANT.search(stem)
    title = re.sub(r"[-_]+", " ", stem[: quant.start()] if quant else stem).strip()
    return (
        reported_text(title) if title.casefold() not in _GENERIC else None,
        quant[1] if quant else None,
    )


def candidate_name(source: Path, variant: Variant, reported: Reported) -> CandidateName:
    file = variant.files[0]
    directory = source.parent if source.name == file.name else source
    folder_title, folder_quant = _parts(directory.name)
    filename = Path(file.name)
    stem = filename.stem if filename.suffix.casefold() in _MODEL_SUFFIXES else file.name
    file_title, file_quant = _parts(stem)
    if folder_quant and not folder_title:
        folder_title, _ = _parts(directory.parent.name)
    fallback = file_title or folder_title
    label = file_quant or folder_quant or ", ".join(variant.quantization) or variant.format
    return CandidateName(reported.title, fallback, VariantName(label, reported.preparer))


@dataclass(frozen=True, slots=True)
class Discovery:
    scan: Scan
    names: tuple[CandidateName, ...]
    excluded_gguf: bool = False

    def display_name(self, indices: tuple[int, ...] = ()) -> str:
        names = tuple(self.names[index] for index in indices) if indices else self.names
        titles = {name.title or name.fallback for name in names}
        if len(titles) == 1 and (title := next(iter(titles))):
            return title
        source = Path(self.scan.source)
        if any(v.files[0].name == source.name for v in self.scan.variants):
            source = source.parent
        folder, _ = _parts(source.name)
        return folder or "Local model"
