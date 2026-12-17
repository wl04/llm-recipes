"""Exact local variant selection and read-only source pins for managed copies."""

import re
from dataclasses import asdict
from pathlib import Path

from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.domain.contracts import Problem, Reason, canonical, digest
from llm_recipes.domain.json_input import decode, fields

NON_GGUF = "non_gguf"


class SelectionChanged(Problem):
    """The scan succeeded but no longer resolves the exact local selection."""

    def __init__(self) -> None:
        super().__init__(Reason.CHANGED, "Local variant selection changed or is ambiguous")


def selection_key(variant: Variant) -> str:
    return digest(asdict(variant))


def selection(keys: tuple[str, ...]) -> tuple[str, ...]:
    if (
        not isinstance(keys, tuple)
        or len(keys) > 4096
        or any(not isinstance(k, str) or not re.fullmatch("[0-9a-f]{64}", k) for k in keys)
        or len(keys) != len(set(keys))
    ):
        raise Problem(Reason.INVALID, "Expected distinct local variant fingerprints")
    return tuple(sorted(keys))


def read_selection(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str) or not isinstance(keys := decode(raw.encode()), list) or not keys:
        raise Problem(Reason.INVALID, "Expected a nonempty variant selection")
    result = selection(tuple(keys))
    if canonical(result) != raw:
        raise Problem(Reason.INVALID, "Expected canonical variant selection")
    return result


def observed(scan: Scan) -> tuple[ModelFile, ...]:
    return tuple(dict.fromkeys(f for variant in scan.variants for f in variant.files))


def select(scan: Scan, keys: tuple[str, ...]) -> Scan:
    if not keys:
        return scan
    requested = set(keys)
    variants = tuple(v for v in scan.variants if selection_key(v) in requested)
    if len(variants) != len(keys) or {selection_key(v) for v in variants} != requested:
        raise SelectionChanged()
    # Discovery emits complete variants only. Its blockers describe excluded file sets.
    files = observed(Scan(scan.source, variants, 0))
    unique = {f.sha256: f.size for f in files}
    return Scan(scan.source, variants, sum(f.size for f in files) - sum(unique.values()))


def validate_local(file: ModelFile, *, require_hash: bool = True) -> None:
    if (
        not file.name.strip()
        or file.name in (".", "..")
        or Path(file.name).name != file.name
        or not file.name.isprintable()
        or not file.path.isprintable()
        or not Path(file.path).is_absolute()
        or ".." in Path(file.path).parts
        or file.ownership != "external"
        or ((file.sha256 or require_hash) and not re.fullmatch("[0-9a-f]{64}", file.sha256))
        or not 0 <= file.size < 2**63
        or file.device < 0
        or file.inode <= 0
        or file.changed_ns <= 0
    ):
        raise Problem(Reason.INVALID, "Invalid local model file")


def local_file(value: object, *, require_hash: bool = True) -> ModelFile:
    row = fields(
        value,
        {"name", "path", "size", "sha256", "device", "inode", "ownership", "changed_ns"},
        "local file",
    )
    name, path, sha, owner = row["name"], row["path"], row["sha256"], row["ownership"]
    size, device, inode, changed = row["size"], row["device"], row["inode"], row["changed_ns"]
    if (
        not isinstance(name, str)
        or not isinstance(path, str)
        or not isinstance(sha, str)
        or not isinstance(owner, str)
        or type(size) is not int
        or type(device) is not int
        or type(inode) is not int
        or type(changed) is not int
    ):
        raise Problem(Reason.INVALID, "Invalid local model file fields")
    file = ModelFile(name, path, sha, size, device, inode, owner, changed)
    validate_local(file, require_hash=require_hash)
    return file


def copy_blockers(files: tuple[ModelFile, ...]) -> tuple[str, ...]:
    for file in files:
        validate_local(file)
    if len({f.sha256 for f in files}) != len(files):
        return ("Duplicate content would alias a managed blob; select one file per digest",)
    if len({f.name.casefold() for f in files}) != len(files) or len(
        {(f.device, f.inode) for f in files}
    ) != len(files):
        return ("Ambiguous local file aliases",)
    return ()


def read_copy(value: object) -> tuple[ModelFile, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 4096:
        raise Problem(Reason.INVALID, "Expected a bounded local model file set")
    files = tuple(local_file(item) for item in value)
    if blockers := copy_blockers(files):
        raise Problem(Reason.INVALID, blockers[0])
    return files
