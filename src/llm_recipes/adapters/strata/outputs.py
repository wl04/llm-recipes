"""Check native converter evidence in an isolated, regular-file output inventory."""

import hashlib
import math
import re
import stat
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document

from .conversion import (
    PROJECTOR_SHA256,
    PROJECTOR_SIZE,
    Q2_EXPERT_BYTES,
    Conversion,
    DenseTensor,
    PackLayout,
)

_LIMIT = 16 << 20
_ALIGN = 64
# Bytes per element in dense.bin and in the engine's destination pool.
_WIDTHS = {2: (4, 4), 3: (4, 2), 4: (2, 2), 5: (2, 2)}


def _size(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or path.resolve() != path.absolute():
        raise Problem(Reason.INVALID, "Expected a nonempty regular Strata output")
    return info.st_size


def _record(path: Path) -> bytes:
    if _size(path) > _LIMIT:
        raise Problem(Reason.INVALID, "Oversized Strata conversion record")
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise Problem(Reason.INVALID, "Oversized Strata conversion record")
    return raw


def _uint(field: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", field) or (number := int(field)) >= 2**64:
        raise Problem(Reason.INVALID, "Invalid Strata index number")
    return number


def _dense_row(
    fields: list[str], tensor: DenseTensor, cursor: int, size: int
) -> tuple[int, int, int]:
    file, kind, offset, length, dest, allocated, *tail = map(_uint, fields[1:])
    dimensions = len(tail) - 10
    shape = (*tensor.shape, *((0,) * (dimensions - len(tensor.shape))))
    if (
        file != 0
        or kind != tensor.kind
        or dest != cursor
        or tuple(tail[:dimensions]) != shape
        or any(tail[-7:])
    ):
        raise Problem(Reason.INVALID, "Invalid Strata dense shape or allocation")
    encoding = tail[dimensions:-7]
    if kind == 0:
        # Native matrices carry only their shape and do not advance the pool cursor.
        if offset or length or allocated or encoding != [8, 0, 32]:
            raise Problem(Reason.INVALID, "Invalid native Strata matrix")
        return 0, 0, 0
    elements = math.prod(tensor.shape)
    if (
        encoding != [0, 0, 1]
        or length != elements * _WIDTHS[kind][0]
        or allocated != elements * _WIDTHS[kind][1]
        or offset % _ALIGN
        or offset + length > size
    ):
        raise Problem(Reason.INVALID, "Invalid stored Strata tensor extent")
    return offset, length, allocated


def _pack_index(pack: Path, first: str, layout: PackLayout) -> None:
    header, counts, *rows = _record(pack / "index.txt").decode().splitlines()
    version = 4 if any(len(t.shape) == 3 for t in layout.dense) else 3
    match = re.fullmatch(r"# align 64 pool ([0-9]+) tensors ([0-9]+)", counts)
    if (
        not header.startswith(f"# strata pack index v{version} ")
        or not header.endswith(f" from {first}")
        or not match
        or _uint(match[2]) != len(rows)
        or len(rows) != len(layout.dense)
    ):
        raise Problem(Reason.INVALID, "Incomplete or incompatible Strata pack index")
    size = _size(pack / "dense.bin")
    remaining = {tensor.name: tensor for tensor in layout.dense}
    cursor = 0
    spans = []
    for row in rows:
        fields = row.split()
        if len(fields) != (19 if version == 3 else 20) or fields[0] not in remaining:
            raise Problem(Reason.INVALID, "Unexpected or duplicate Strata tensor row")
        tensor = remaining.pop(fields[0])
        offset, length, allocated = _dense_row(fields, tensor, cursor, size)
        if length:
            spans.append((offset, offset + length))
        cursor += allocated + (-allocated % _ALIGN)
    if not spans or cursor != _uint(match[1]):
        raise Problem(Reason.INVALID, "Invalid Strata dense pool size")
    end = 0
    for offset, limit in sorted(spans):
        if offset < end:
            raise Problem(Reason.INVALID, "Overlapping Strata dense extents")
        end = limit


def _native_experts(pack: Path, first: str, layout: PackLayout) -> None:
    header, *rows = _record(pack / "native_experts.txt").decode().splitlines()
    match = re.fullmatch(
        r"# strata native experts v([345]): .*\(n_expert ([0-9]+), total ([0-9]+); "
        rf"absolute offsets in {re.escape(first)}, .*",
        header,
    )
    if not match or _uint(match[2]) != layout.expert_count or len(rows) != len(layout.layers):
        raise Problem(Reason.INVALID, "Incomplete Strata native expert layout")
    if match[1] == "5":
        _size(pack / "hadamard.txt")
    cursor = 0
    for index, (row, roles) in enumerate(zip(rows, layout.layers, strict=True)):
        fields = row.split()
        if len(fields) not in (8, 9):
            raise Problem(Reason.INVALID, "Invalid Strata native expert row")
        names = fields[8].split(",") if len(fields) == 9 else [first]
        if len(names) == 1:
            names *= 3
        elif match[1] == "3" or len(names) != 3:
            raise Problem(Reason.INVALID, "Invalid Strata expert shard list")
        length = sum(role.length for role in roles)
        expected = [index, roles[0].kind, roles[2].kind, cursor, length // layout.expert_count]
        if list(map(_uint, fields[:5])) != expected:
            raise Problem(Reason.INVALID, "Strata expert coverage differs from source")
        for role, shard, offset in zip(roles, names, fields[5:8], strict=True):
            if (shard or first) != role.shard or _uint(offset) != role.offset:
                raise Problem(Reason.INVALID, "Invalid Strata expert shard or offset")
        cursor += length
    if cursor != _uint(match[3]):
        raise Problem(Reason.INVALID, "Invalid Strata expert total")


def _pack(conversion: Conversion, pack: Path) -> None:
    if conversion.layout is None:
        raise Problem(Reason.INVALID, "Missing verified Strata source layout")
    shards = {Path(file.name).name: file.size for file in conversion.files}
    sources = [{"name": name, "size": size} for name, size in shards.items()]
    evidence = document(_record(pack / "conversions.json"), limit=_LIMIT)
    compat = dict(conversion.settings)["compat_bf16"]
    if (
        canonical(evidence.get("source_shards")) != canonical(sources)
        or evidence.get("compat_bf16") is not compat
    ):
        raise Problem(Reason.CHANGED, "Strata converter settings or sources differ")
    if compat:
        document(_record(pack / "compat-bf16.json"), limit=_LIMIT)
    first = next(iter(shards))
    _pack_index(pack, first, conversion.layout)
    _native_experts(pack, first, conversion.layout)


def _draft(folder: Path) -> None:
    if _size(folder / "experts.bin") != Q2_EXPERT_BYTES:
        raise Problem(Reason.INVALID, "Incorrect Q2_0 expert size")
    size = _size(folder / "dense.bin")
    names: set[str] = set()
    for row in _record(folder / "dense.txt").decode().splitlines():
        name, kind, rows, cols, offset, length = row.split()
        if (
            name in names
            or kind not in {"q8_0", "bf16", "f32"}
            or min(int(rows), int(cols), int(length)) <= 0
            or int(offset) < 0
            or int(offset) + int(length) > size
        ):
            raise Problem(Reason.INVALID, "Invalid MTP dense tensor")
        names.add(name)
    if not names:
        raise Problem(Reason.INVALID, "Empty MTP tensor index")


def verify_outputs(conversion: Conversion, root: Path) -> None:
    """Validate required layouts before the host binds its complete output digest receipt."""
    try:
        for name in conversion.outputs:
            _size(root / name)
        match conversion.role:
            case "pack":
                _pack(conversion, root / "pack")
            case "mtp":
                _draft(root / "mtp")
            case "projector":
                path = root / "projector.gguf"
                if _size(path) != PROJECTOR_SIZE:
                    raise Problem(Reason.CHANGED, "Incorrect Q8_0 projector size")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != PROJECTOR_SHA256:
                        raise Problem(Reason.CHANGED, "Incorrect Q8_0 projector digest")
            case _:
                raise Problem(Reason.INVALID, "Unknown Strata conversion")
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing Strata conversion output") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect Strata conversion output") from exc
    except ValueError as exc:
        raise Problem(Reason.INVALID, "Malformed Strata conversion record") from exc
