"""Model file records and variant fingerprints."""

import re
from dataclasses import asdict
from pathlib import Path

from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.domain.json_input import fields


def selection_key(variant: Variant) -> str:
    return digest(asdict(variant))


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
