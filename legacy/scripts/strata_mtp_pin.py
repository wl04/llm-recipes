"""Read the pinned MTP source contract without executing the candidate tool."""

import ast
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, TypeGuard

from model_artifacts import FileRecord, artifact_path
from private_records import read_bounded_record

STRATA_MTP_REPOSITORY = "Qwen/Qwen3.8-Flash-Next"
TOOLS_DIRECTORY = Path("/opt/src/strata/tools")
FETCH_TOOL = str(TOOLS_DIRECTORY / "mtp_fetch.py")
MTP_PACK_CONVERTERS = ("mtp_pack.py", "_paths.py")
MTP_CONVERTERS = (*MTP_PACK_CONVERTERS, "mtp_rt.py")
Q2_EXPERT_BYTES = 512 * 3 * (2560 * 640 * 18 // 64)
# These releases share the converters, tokenizer helper, GGUF helpers and vocabulary.
LEGACY_EQUIVALENT = {
    "d46f5f268f8ed797e83a5c63a69bffbd7a581cf6",  # v0.2.21
    "4560d03793482ef367294cfbd86a4df8d5679e72",  # v0.2.23
}


def _literal(tree: ast.Module, name: str) -> object:
    assignments = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]
    if len(assignments) != 1:
        raise ValueError(f"Expected one literal {name} in the MTP tool")
    return ast.literal_eval(assignments[0])


def _is_tensor_table(hashes: object) -> TypeGuard[dict[str, str]]:
    return bool(
        isinstance(hashes, dict)
        and hashes
        and all(
            isinstance(name, str)
            and re.fullmatch(r"mtp\.[A-Za-z0-9_.-]+", name)
            and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in hashes.items()
        )
    )


def reviewed_tensor_hashes(source: str, repository: str, revision: str) -> dict[str, str]:
    """Read compatibility data only; the candidate does not control request URLs."""
    try:
        tree = ast.parse(source)
        tool_revision = _literal(tree, "PINNED_REVISION")
        hashes = _literal(tree, "SHA256")
    except SyntaxError as error:
        raise ValueError("Invalid candidate MTP fetch tool") from error
    if repository != STRATA_MTP_REPOSITORY or tool_revision != revision:
        raise ValueError("MTP source or revision differs from the pinned checkpoint")
    if not _is_tensor_table(hashes):
        raise ValueError("No complete tensor SHA-256 table in the candidate MTP fetch tool")
    return hashes


def validate_tensor_source(source: Path, url: str, hashes: dict[str, str] | None = None) -> None:
    """Check the cache layout; verify payloads against candidate pins at execution."""

    def read_record(name: str) -> object:
        path = artifact_path(source, name)
        try:
            return json.loads(read_bounded_record(path))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Invalid MTP cache record: {path}") from error

    inventory = read_record("mtp-inventory.json")
    manifest = read_record("mtp-manifest.json")
    if not isinstance(inventory, dict) or inventory.get("repo") != url:
        raise ValueError(f"Different MTP checkpoint at {source}")
    if (
        not isinstance(manifest, list)
        or not manifest
        or (hashes is not None and len(manifest) != len(hashes))
    ):
        raise ValueError(f"Incomplete tensor manifest at {source}")
    seen = set()
    for row in manifest:
        if not isinstance(row, dict):
            raise ValueError(f"Invalid tensor manifest at {source}")
        name = row.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[\w.-]+", name)
            or name in seen
            or (hashes is not None and name not in hashes)
        ):
            raise ValueError(f"Unexpected tensor {name!r} at {source}")
        seen.add(name)
        relative = f"tensors/{name}.bin"
        shape = row.get("shape")
        digest = row.get("sha256")
        path = artifact_path(source, relative)
        if (
            row.get("file") != relative
            or row.get("dtype") != "BF16"
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or (hashes is not None and digest != hashes[name])
            or not isinstance(shape, list)
            or not shape
            or not all(type(dim) is int and dim > 0 for dim in shape)
            or not path.is_file()
            or path.stat().st_size != 2 * math.prod(shape)
        ):
            raise ValueError(f"Invalid MTP tensor metadata: {path}")
        if hashes is not None:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"MTP tensor checksum mismatch: {path}")


def donor_mtp_tensor_source(
    donor: Path,
    models: dict[str, Any],
    repository: str,
    revision: str,
    hashes: dict[str, str] | None = None,
) -> Path | None:
    """Verify donor-local tensors when the preparation records the same checkpoint."""
    source = artifact_path(donor, "mtp")
    manifest = artifact_path(source, "mtp-manifest.json")
    try:
        manifest.lstat()
    except FileNotFoundError:
        return None
    recorded = models.get("mtp", {})
    if recorded.get("repository") != repository or recorded.get("revision") != revision:
        return None
    url = f"https://huggingface.co/{repository}/resolve/{revision}/"
    validate_tensor_source(source, url, hashes)
    return source


def validate_draft_layout(folder: Path, quantization: str, *, q2_expert_bytes: int) -> None:
    dense_bytes = (folder / "dense.bin").stat().st_size
    names: set[str] = set()
    index = folder / "dense.txt"
    for line in index.read_text().splitlines():
        name, kind, rows, cols, offset, size = line.split()
        begin, length = int(offset), int(size)
        if (
            name in names
            or kind not in {"q8_0", "bf16", "f32"}
            or min(int(rows), int(cols), length) <= 0
            or begin < 0
            or begin + length > dense_bytes
        ):
            raise ValueError(f"Invalid MTP dense tensor: {index}: {line}")
        names.add(name)
    if not names:
        raise ValueError(f"Empty MTP dense index: {index}")
    experts = folder / "experts.bin"
    if quantization == "q2_0":
        if experts.stat().st_size != q2_expert_bytes:
            raise ValueError(f"Incorrect Q2_0 expert data size: {experts}")
    elif not (folder / "experts.txt").is_file():
        raise ValueError(f"Missing native MTP expert layout: {folder / 'experts.txt'}")


def legacy_tools_match(donor: dict[str, Any], build: dict[str, Any]) -> bool:
    old, new = donor["sources"], build["sources"]
    old_rev, new_rev = old["strata"]["revision"], new["strata"]["revision"]
    return old.get("llama_cpp") == new.get("llama_cpp") and (
        old_rev == new_rev or {old_rev, new_rev} <= LEGACY_EQUIVALENT
    )


def mtp_artifact_matches(
    record: dict[str, Any], inputs: dict[str, Any], tools: dict[str, Any]
) -> bool:
    """Match the exact conversion inputs and tools, independent of the producer image."""
    return bool(inputs == record["inputs"] and tools == record["tools"])


def mtp_conversion_inputs(record: dict[str, Any], converters: tuple[str, ...]) -> dict[str, Any]:
    """Distinguish a usable conversion receipt from malformed evidence."""
    inputs, tools, producer = record.get("inputs"), record.get("tools"), record.get("producer")
    if (
        not isinstance(inputs, dict)
        or not isinstance(tools, dict)
        or not isinstance(producer, dict)
        or not producer
        or not all(
            isinstance(inputs.get(key), str) and inputs[key]
            for key in ("repository", "revision", "expert_quantization")
        )
        or tools.keys() != {"llama_cpp", *converters}
        or (tools["llama_cpp"] is not None and not isinstance(tools["llama_cpp"], dict))
        or not all(
            isinstance(tools[name], str) and re.fullmatch(r"[0-9a-f]{64}", tools[name])
            for name in converters
        )
    ):
        raise ValueError("Incomplete MTP conversion receipt")
    if not _is_tensor_table(inputs.get("tensors")):
        raise ValueError("Invalid tensor pins in the MTP conversion receipt")
    return inputs


def mtp_gguf_inventory(record: dict[str, Any], quantization: str) -> dict[str, FileRecord]:
    """Require file evidence and the producer retained when the GGUF is reused."""
    producer, files = record.get("producer"), record.get("files")
    if (
        not isinstance(producer, dict)
        or not producer
        or not isinstance(files, dict)
        or f"mtp-{quantization}.gguf" not in files
    ):
        raise ValueError("Incomplete MTP GGUF receipt")
    return files
