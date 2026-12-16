"""Bounded GGUF v3 and safetensors header inspection. Never map or deserialize weights."""

import math
import re
import struct
from dataclasses import dataclass, field
from typing import BinaryIO

from llm_recipes.application.models.naming import Reported, reported_text
from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar
from llm_recipes.domain.json_input import document, fields

LIMIT = 16 << 20
MAX_TENSORS = 100_000
_WIDTHS = {
    0: ("F32", 1, 4),
    1: ("F16", 1, 2),
    2: ("Q4_0", 32, 18),
    3: ("Q4_1", 32, 20),
    6: ("Q5_0", 32, 22),
    7: ("Q5_1", 32, 24),
    8: ("Q8_0", 32, 34),
    10: ("Q2_K", 256, 84),
    11: ("Q3_K", 256, 110),
    12: ("Q4_K", 256, 144),
    13: ("Q5_K", 256, 176),
    14: ("Q6_K", 256, 210),
    18: ("IQ3_XXS", 256, 98),
    20: ("IQ4_NL", 32, 18),
    21: ("IQ3_S", 256, 110),
    22: ("IQ2_S", 256, 82),
    23: ("IQ4_XS", 256, 136),
    30: ("BF16", 1, 2),
    42: ("Q2_0", 64, 18),
}
_SIZES = {
    "F32": 4,
    "F16": 2,
    "BF16": 2,
    "F64": 8,
    "BOOL": 1,
    "F8_E4M3": 1,
    "F8_E5M2": 1,
    **{f"{sign}{bits}": bits // 8 for sign in "IU" for bits in (8, 16, 32, 64)},
}


@dataclass(frozen=True)
class Header:
    format: str
    tensors: tuple[str, ...]
    types: tuple[str, ...]
    architecture: str | None = None
    shard: int = 0
    count: int = 1
    metadata: Options = ()
    reported: Reported = field(default_factory=Reported)


def invalid() -> Problem:
    return Problem(Reason.INVALID, "Inconsistent or truncated model metadata")


def _layout(ranges: list[tuple[int, int]], size: int, alignment: int) -> None:
    end = 0
    for start, stop in sorted(ranges):
        if start != end + (-end % alignment) or stop <= start or stop > size:
            raise invalid()
        end = stop
    if not end or size not in (end, end + (-end % alignment)):
        raise invalid()


def _safe(raw: bytes, size: int) -> Header:
    tensors = document(raw, limit=LIMIT)
    tensors.pop("__metadata__", None)
    if not 0 < len(tensors) <= MAX_TENSORS:
        raise invalid()
    ranges: list[tuple[int, int]] = []
    types = set()
    observed: dict[str, Scalar] = {}
    for name, value in tensors.items():
        entry = fields(value, {"dtype", "shape", "data_offsets"}, "tensor")
        dtype, shape, offsets = entry["dtype"], entry["shape"], entry["data_offsets"]
        if (
            not name
            or not name.isprintable()
            or not isinstance(dtype, str)
            or not isinstance(shape, list)
            or len(shape) > 8
            or not all(type(n) is int and 0 < n <= 2**48 for n in shape)
            or not isinstance(offsets, list)
            or len(offsets) != 2
            or not all(type(n) is int for n in offsets)
        ):
            raise invalid()
        if dtype not in _SIZES:
            raise Problem(Reason.UNSUPPORTED, "Unknown tensor representation")
        start, end = offsets
        if end - start != math.prod(shape) * _SIZES[dtype]:
            raise invalid()
        ranges.append((start, end))
        types.add(dtype)
        observed[f"tensor.{name}"] = ":".join((dtype, *map(str, shape)))
    _layout(ranges, size, 1)
    return Header(
        "safetensors",
        tuple(sorted(tensors)),
        tuple(sorted(types)),
        metadata=tuple(observed.items()),
    )


class _Prefix:
    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.elements = 0

    def take(self, size: int) -> bytes:
        if size > LIMIT - self.stream.tell():
            raise invalid()
        raw = self.stream.read(size)
        if len(raw) != size:
            raise invalid()
        return raw

    def uint(self, width: int) -> int:
        return int.from_bytes(self.take(width), "little")

    def text(self) -> str:
        try:
            return self.take(self.uint(8)).decode()
        except UnicodeError as exc:
            raise invalid() from exc

    def value(self) -> Scalar:
        kind = self.uint(4)
        if kind == 8:
            return self.text()
        if kind == 9:
            element, count = self.uint(4), self.uint(8)
            self.elements += count
            if self.elements > 1_000_000 or element in (9,) or element > 12:
                raise invalid()
            if element == 8:
                for _ in range(count):
                    self.take(self.uint(8))
            else:
                self.take(count * struct.calcsize("<" + _SCALARS[element]))
            return None
        if kind >= len(_SCALARS):
            raise invalid()
        fmt = "<" + _SCALARS[kind]
        result: Scalar = struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]
        if isinstance(result, float) and not math.isfinite(result):
            raise invalid()
        return result


_SCALARS = ("B", "b", "H", "h", "I", "i", "f", "?", "x", "x", "Q", "q", "d")


def _gguf(stream: BinaryIO, size: int) -> Header:
    reader = _Prefix(stream)
    if reader.uint(4) != 3:
        raise Problem(Reason.UNSUPPORTED, "Expected a GGUF v3 header")
    count, pairs = reader.uint(8), reader.uint(8)
    if count > MAX_TENSORS or pairs > 4096:
        raise invalid()
    metadata: dict[str, Scalar] = {}
    for _ in range(pairs):
        key = reader.text()
        if not key or len(key) > 256 or key in metadata:
            raise invalid()
        metadata[key] = reader.value()
    arch = metadata.get("general.architecture")
    shard = metadata.get("split.no", 0)
    total = metadata.get("split.count", 1)
    alignment = metadata.get("general.alignment", 32)
    declared = metadata.get("split.tensors.count")
    if (
        (arch is not None and (not isinstance(arch, str) or not arch or not arch.isprintable()))
        or type(shard) is not int
        or type(total) is not int
        or not 0 <= shard < total <= 4096
        or (total > 1 and "split.no" not in metadata)
        or ("split.tensors.count" in metadata and (type(declared) is not int or declared < 1))
        or (not count and (shard != 0 or total == 1 or not arch or not declared))
        or type(alignment) is not int
        or alignment not in (16, 32, 64, 128, 256, 4096)
    ):
        raise invalid()
    names, types = set(), set()
    ranges: list[tuple[int, int]] = []
    experts: dict[str, tuple[int, int, int, tuple[int, ...]]] = {}
    dense: dict[str, str] = {}
    for _ in range(count):
        name, rank = reader.text(), reader.uint(4)
        if (
            not name
            or not name.isprintable()
            or len(name) > 256
            or name in names
            or not 1 <= rank <= 4
        ):
            raise invalid()
        names.add(name)
        shape = tuple(reader.uint(8) for _ in range(rank))
        dtype, offset = reader.uint(4), reader.uint(8)
        if dtype not in _WIDTHS:
            raise Problem(Reason.UNSUPPORTED, "Unknown GGUF quantization; cannot verify layout")
        label, block, width = _WIDTHS[dtype]
        if not all(shape) or shape[0] % block:
            raise invalid()
        types.add(label)
        length = math.prod(shape) // block * width
        ranges.append((offset, offset + length))
        if re.fullmatch(r"blk\.[0-9]+\.ffn_(gate|up|down)_exps\.weight", name):
            experts[name] = (dtype, offset, length, shape)
        elif arch == "qwen4exp" or (shard > 0 and arch is None):
            dense[f"strata.dense.{name}"] = ":".join(map(str, (dtype, *shape)))
    header_end = stream.tell()
    data_start = header_end + (-header_end % alignment)
    if count:
        _layout(ranges, size - data_start, alignment)
    elif size not in (header_end, data_start):
        raise invalid()
    keys = (
        ".context_length",
        ".block_count",
        ".expert_count",
        ".nextn_predict_layers",
        ".embedding_length",
        ".attention.head_count",
        ".attention.head_count_kv",
        "tokenizer.ggml.model",
        "split.tensors.count",
    )
    selected = {
        k: v for k, v in metadata.items() if not k.startswith("strata.") and k.endswith(keys)
    }
    selected.update(dense)
    for name, (dtype, offset, length, shape) in experts.items():
        span = (shard, dtype, data_start + offset, length, *shape)
        selected[f"strata.expert.{name}"] = ":".join(map(str, span))
    facts = tuple(sorted(selected.items()))
    reported = Reported(
        reported_text(metadata.get("general.name")),
        reported_text(metadata.get("general.quantized_by")),
    )
    return Header(
        "gguf", tuple(sorted(names)), tuple(sorted(types)), arch, shard, total, facts, reported
    )


def inspect_header(stream: BinaryIO, size: int) -> Header | None:
    prefix = stream.read(9)
    if prefix[:4] == b"GGUF":
        stream.seek(4)
        return _gguf(stream, size)
    if prefix[8:] == b"{":
        length = int.from_bytes(prefix[:8], "little")
        if not 1 <= length <= min(size - 8, LIMIT):
            raise invalid()
        stream.seek(8)
        return _safe(stream.read(length), size - 8 - length)
    return None
