"""Check native converter evidence in an isolated, regular-file output inventory."""

import hashlib
import re
import stat
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document

from .conversion import PROJECTOR_SHA256, PROJECTOR_SIZE, Q2_EXPERT_BYTES, Conversion

_LIMIT = 16 << 20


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


def _pack_index(pack: Path, first: str) -> None:
    header, counts, *rows = _record(pack / "index.txt").decode().splitlines()
    count = re.fullmatch(r"# align \d+ pool \d+ tensors (\d+)", counts)
    if (
        not header.startswith("# strata pack index v3 ")
        or not header.endswith(f" from {first}")
        or not rows
        or not count
        or int(count[1]) != len(rows)
    ):
        raise Problem(Reason.INVALID, "Incomplete or incompatible Strata pack index")
    size = _size(pack / "dense.bin")
    for row in rows:
        fields = row.split()
        if len(fields) != 19:
            raise Problem(Reason.INVALID, "Invalid Strata tensor row")
        offset, length = map(int, fields[3:5])
        if offset < 0 or length < 0 or (length and (fields[1] != "0" or offset + length > size)):
            raise Problem(Reason.INVALID, "Strata tensor outside standalone dense data")


def _native_experts(pack: Path, first: str, shards: dict[str, int]) -> None:
    header, *rows = _record(pack / "native_experts.txt").decode().splitlines()
    if not rows or not re.match(r"# strata native experts v[345]:", header):
        raise Problem(Reason.INVALID, "Missing Strata native expert layout")
    if "experts v5:" in header:
        _size(pack / "hadamard.txt")
    for row in rows:
        fields = row.split()
        if len(fields) not in (8, 9):
            raise Problem(Reason.INVALID, "Invalid Strata native expert row")
        names = fields[8].split(",") if len(fields) == 9 else [first]
        if len(names) == 1:
            names *= 3
        if len(names) != 3 or any(
            not 0 <= int(offset) < shards.get(name or first, 0)
            for name, offset in zip(names, fields[5:8], strict=True)
        ):
            raise Problem(Reason.INVALID, "Invalid Strata expert shard or offset")


def _pack(conversion: Conversion, pack: Path) -> None:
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
    _pack_index(pack, first)
    _native_experts(pack, first, shards)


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
