"""Read the explicitly selected directory or file without adopting its contents."""

import hashlib
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

from llm_recipes.application.models import (
    SAFETENSORS_SIDECARS,
    TOKENIZER_FILES,
    ModelFile,
    Scan,
    Variant,
    safetensors_shard_prefix,
    safetensors_shards_complete,
)
from llm_recipes.application.models.naming import CandidateName, Discovery, Reported, candidate_name
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Problem, Reason, Scalar
from llm_recipes.domain.json_input import document

from .blobs import require_external
from .metadata import LIMIT, Header, inspect_header, invalid
from .snapshots import snapshot_source

type MTPReader = Callable[[tuple[ModelFile, ...], bytes, bytes], Variant]
_MTP = ("mtp-inventory.json", "mtp-manifest.json")
_TOKENIZER_LIMIT = 64 << 20
_RAD_EXCLUSIONS_SHOWN = 8


@dataclass(frozen=True, slots=True)
class AssetPins:
    radiance: tuple[int, str]
    projector: tuple[int, str]


@dataclass(frozen=True)
class _Part:
    file: ModelFile
    header: Header


def _target(path: Path) -> Path:
    if path.is_symlink():
        raise Problem(Reason.INVALID, "Expected a regular model file")
    if path.resolve(strict=True) != path:
        raise Problem(Reason.CHANGED, "Model directory changed")
    return path


def _digest_exact(stream: BinaryIO, size: int) -> str:
    sha = hashlib.sha256()
    while size:
        chunk = stream.read(min(size, 1 << 20))
        if not chunk:
            raise Problem(Reason.CHANGED, "Model file changed during inspection")
        size -= len(chunk)
        sha.update(chunk)
    return sha.hexdigest()


def _asset_pin(header: Header | None, pins: AssetPins | None) -> tuple[int, str] | None:
    if header is None:
        return None
    if header.format == "rad":
        if pins is None:
            raise Problem(Reason.BLOCKED, "Radiance model pin is unavailable")
        return pins.radiance
    if header.format == "gguf" and header.architecture == "clip":
        if pins is None or header.count != 1 or "BF16" not in header.types:
            raise Problem(Reason.BLOCKED, "Expected the pinned Strata BF16 projector")
        return pins.projector
    return None


def _read(
    path: Path,
    name: str,
    *,
    external: bool,
    mtp_files: dict[str, bytes] | None = None,
    checksum: bool = True,
    tokenizer_checksum: bool = False,
    import_pins: AssetPins | None = None,
    snapshot_links: bool = False,
) -> tuple[ModelFile, Header | None, dict[str, object]] | None:
    target, link_stamp = snapshot_source(path) if snapshot_links else (_target(path), None)
    before = target.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise Problem(Reason.INVALID, "Expected a regular model file")
    if not name.isprintable() or not str(target).isprintable():
        raise invalid()
    meta: dict[str, object] = {}
    fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        stat_before = os.fstat(fd)
        if not os.path.samestat(before, stat_before) or not stat.S_ISREG(stat_before.st_mode):
            raise Problem(Reason.CHANGED, "Model file changed before opening")
        if external:
            require_external(fd)
        if mtp_files is not None:
            header = None
            if name in _MTP:
                content = stream.read((1 << 20) + 1)
                if len(content) > 1 << 20:
                    raise invalid()
                mtp_files[name] = content
        elif name in SAFETENSORS_SIDECARS:
            header = None
            if name in {"config.json", "model.safetensors.index.json", "quantization_config.json"}:
                meta = document(stream.read(LIMIT + 1), limit=LIMIT)
        elif name.endswith(".rad"):
            if before.st_size == 0:
                raise invalid()
            header = Header("rad", (), ())
        else:
            header = inspect_header(stream, before.st_size)
            if header is None:
                if Path(name).suffix in (".safetensors", ".gguf"):
                    raise invalid()
                return None
        sha = ""
        if checksum:
            stream.seek(0)
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        elif tokenizer_checksum:
            if before.st_size > _TOKENIZER_LIMIT:
                raise Problem(Reason.INVALID, "Tokenizer file exceeds 64 MiB")
            stream.seek(0)
            sha = _digest_exact(stream, before.st_size)
        elif pin := _asset_pin(header, import_pins):
            if before.st_size != pin[0]:
                raise Problem(Reason.BLOCKED, "Asset size does not match its pin", name)
            stream.seek(0)
            sha = _digest_exact(stream, before.st_size)
            if sha != pin[1]:
                raise Problem(Reason.BLOCKED, "Asset SHA-256 does not match its pin", name)
        after = os.fstat(fd)
        current = snapshot_source(path) if snapshot_links else (_target(path), None)
        if (
            current != (target, link_stamp)
            or not os.path.samestat(after, target.lstat())
            or after.st_ctime_ns != before.st_ctime_ns
            or after.st_size != before.st_size
        ):
            raise Problem(Reason.CHANGED, "Model file changed during inspection")
    file = ModelFile(
        name,
        str(path if snapshot_links else target),
        sha,
        before.st_size,
        before.st_dev,
        before.st_ino,
        changed_ns=before.st_ctime_ns,
    )
    return file, header, meta


def _quantization(config: object) -> dict[str, Scalar]:
    if not isinstance(config, dict):
        raise invalid()
    method = config.get("quant_method")
    if not isinstance(method, str) or not method or not method.isprintable():
        raise invalid()
    result: dict[str, Scalar] = {"quant_method": method}
    if "bits" in config:
        bits = config["bits"]
        if type(bits) not in (int, float) or not 0 < bits <= 64:
            raise invalid()
        result["quant_bits"] = bits
    return result


def _variant(parts: list[_Part], support: list[ModelFile], config: dict[str, object]) -> Variant:
    first = parts[0].header
    names = [name for part in parts for name in part.header.tensors]
    if len(set(names)) != len(names):
        raise invalid()
    types = {kind for part in parts for kind in part.header.types}
    architecture = first.architecture
    metadata: dict[str, Scalar] = {}
    if first.format == "gguf":
        for part in parts:
            if "per_layer_token_embd.weight" in part.header.tensors:
                metadata["strata.ple_shard"] = part.header.shard
            for key, value in part.header.metadata:
                if key.startswith("strata.dense.") and architecture != "qwen4exp":
                    continue
                if key in metadata and metadata[key] != value:
                    raise invalid()
                metadata[key] = value
        if metadata.get("split.tensors.count", len(names)) != len(names):
            raise invalid()
    elif first.format == "safetensors":
        for part in parts:
            metadata.update(part.header.metadata)
        if "quantization_config" in config:
            metadata.update(_quantization(config["quantization_config"]))
        if "tie_word_embeddings" in config:
            tied = config["tie_word_embeddings"]
            if not isinstance(tied, bool):
                raise invalid()
            metadata["tie_word_embeddings"] = tied
        model_type = config.get("model_type")
        if model_type is not None:
            if not isinstance(model_type, str) or not model_type.isprintable():
                raise invalid()
            architecture = model_type
        for key in (
            "num_hidden_layers",
            "hidden_size",
            "num_attention_heads",
            "num_key_value_heads",
            "max_position_embeddings",
            "head_dim",
            "intermediate_size",
            "vocab_size",
        ):
            if key in config:
                number = config[key]
                if type(number) is not int or number <= 0:
                    raise invalid()
                metadata[key] = number
    files = (*(part.file for part in parts), *support)
    return Variant(
        first.format,
        architecture,
        tuple(sorted(types)),
        tuple(sorted(names)),
        files,
        tuple(sorted(metadata.items())),
    )


def _consensus(values: set[str | None]) -> str | None:
    values.discard(None)
    return next(iter(values)) if len(values) == 1 else None


def _assemble(
    source: Path,
    paths: list[tuple[Path, str]],
    *,
    external: bool = True,
    mtp: MTPReader | None = None,
    checksum: bool = True,
    hash_tokenizers: bool = False,
    import_pins: AssetPins | None = None,
    snapshot_links: bool = False,
) -> Discovery:
    variants: list[Variant] = []
    reports: dict[ModelFile, Reported] = {}
    blockers: list[str] = []
    split: list[_Part] = []
    safe: list[_Part] = []
    support: list[ModelFile] = []
    seen: set[str] = set()
    identities: set[tuple[int, int]] = set()
    duplicates = 0
    index: dict[str, object] | None = None
    config: dict[str, object] = {}
    quantization: dict[str, object] | None = None
    mtp_bytes: dict[str, bytes] = {}
    mtp_files: dict[str, ModelFile] = {}
    has_mtp = any(name in _MTP for _, name in paths)
    if has_mtp and mtp is None:
        raise Problem(Reason.UNSUPPORTED, "Tensor manifest reader unavailable")
    for path, name in sorted(paths):
        if path.is_dir() and not path.is_symlink():
            continue
        tensor = has_mtp and (name in _MTP or (name.startswith("mtp.") and name.endswith(".bin")))
        result = _read(
            path,
            name,
            external=external,
            mtp_files=mtp_bytes if tensor else None,
            checksum=checksum or tensor,
            tokenizer_checksum=hash_tokenizers and name in TOKENIZER_FILES,
            import_pins=import_pins,
            snapshot_links=snapshot_links,
        )
        if not result:
            continue
        file, header, info = result
        if header and header.format == "gguf":
            reports[file] = header.reported
        if (file.device, file.inode) in identities:
            raise Problem(Reason.INVALID, "Aliased model files")
        identities.add((file.device, file.inode))
        if file.sha256:
            if file.sha256 in seen:
                duplicates += file.size
            seen.add(file.sha256)
        if tensor:
            if name in mtp_files:
                raise Problem(Reason.INVALID, "Duplicate tensor basename")
            mtp_files[name] = file
        elif header is None:
            support.append(file)
            if name == "config.json":
                config = info
            elif name == "quantization_config.json":
                quantization = info
            elif name.endswith(".index.json"):
                index = info
        elif header.format == "safetensors":
            safe.append(_Part(file, header))
        elif header.count > 1:
            split.append(_Part(file, header))
        else:
            variants.append(_variant([_Part(file, header)], [], {}))
    if has_mtp and mtp:
        if mtp_bytes.keys() != set(_MTP):
            raise Problem(Reason.INVALID, "Incomplete tensor records")
        files = tuple(mtp_files[key] for key in sorted(mtp_files))
        variants.append(mtp(files, mtp_bytes[_MTP[0]], mtp_bytes[_MTP[1]]))
    if split:
        split.sort(key=lambda x: x.header.shard)
        first = split[0].header
        if any(
            x.header.count != first.count
            or (x.header.architecture is not None and x.header.architecture != first.architecture)
            or (
                x.header.architecture is None
                and first.architecture is not None
                and "split.tensors.count" not in dict(x.header.metadata)
            )
            for x in split
        ) or len({x.header.shard for x in split}) != len(split):
            raise invalid()
        if len(split) != first.count:
            blockers.append(f"Missing GGUF shards: found {len(split)} of {first.count}")
        else:
            variants.append(_variant(split, [], {}))
    if safe and quantization is not None:
        if "quantization_config" in config and _quantization(
            config["quantization_config"]
        ) != _quantization(quantization):
            raise invalid()
        config["quantization_config"] = quantization
    if index is not None:
        mapping = index.get("weight_map")
        if not isinstance(mapping, dict) or not mapping:
            raise invalid()
        if not all(
            isinstance(name, str)
            and name.isprintable()
            and Path(name).name == name
            and Path(name).suffix == ".safetensors"
            and "\\" not in name
            for name in mapping.values()
        ):
            raise Problem(Reason.INVALID, "Invalid SafeTensors shard filename in model index")
        actual = {name: part.file.name for part in safe for name in part.header.tensors}
        missing = set(mapping.values()) - {part.file.name for part in safe}
        if missing:
            blockers.append("Missing safetensors shards: " + ", ".join(sorted(missing)))
        elif actual != mapping:
            raise invalid()
        else:
            variants.append(_variant(safe, support, config))
    elif len(safe) > 1:
        blockers.append("Multiple safetensors files require a shard index")
    elif safe:
        variants.append(_variant(safe, support, config))
    if not variants and not blockers:
        blockers.append("No supported model data found")
    names = []
    for variant in variants:
        found = [reports[file] for file in variant.files if file in reports]
        reported = Reported(
            _consensus({item.title for item in found}),
            _consensus({item.preparer for item in found}),
        )
        names.append(candidate_name(source, variant, reported))
    return Discovery(Scan(str(source), tuple(variants), duplicates, tuple(blockers)), tuple(names))


def inspect_local(source: Path, *, mtp: MTPReader | None = None) -> Scan:
    return discover_local(source, mtp=mtp).scan


def discover_local(source: Path, *, mtp: MTPReader | None = None) -> Discovery:
    try:
        if not source.is_absolute() or source.resolve(strict=True) != source or source == Path("/"):
            raise Problem(Reason.INVALID, "Select a canonical local model path")
        if not source.is_dir():
            return _assemble(source, [(source, source.name)])
        before = source.stat()
        paths: list[Path] = []
        for entry in source.iterdir():
            if len(paths) >= 4096:
                raise Problem(Reason.BLOCKED, "Select a smaller model directory")
            paths.append(entry)
        tensor_root = source / "tensors"
        nested = tensor_root in paths and any(path.name in _MTP for path in paths)
        tensor_stat = None
        if nested:
            tensor_stat = tensor_root.lstat()
            if not stat.S_ISDIR(tensor_stat.st_mode) or tensor_root.resolve() != tensor_root:
                raise Problem(Reason.INVALID, "Expected a local tensor directory")
            for entry in tensor_root.iterdir():
                if len(paths) >= 4096 or not re.fullmatch(r"mtp\.[\w.-]+\.bin", entry.name):
                    raise invalid()
                paths.append(entry)
        scan = _assemble(source, [(p, p.name) for p in paths], mtp=mtp)
        if tensor_stat is not None and tensor_root.lstat().st_ctime_ns != tensor_stat.st_ctime_ns:
            raise Problem(Reason.CHANGED, "Tensor directory changed during inspection")
        after = source.stat()
        if before.st_ctime_ns != after.st_ctime_ns or not os.path.samestat(before, after):
            raise Problem(Reason.CHANGED, "Directory changed during inspection")
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Model source missing") from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Model source inaccessible") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Could not inspect local model") from exc
    return scan


def _safetensors_blocker(variant: Variant) -> str:
    filenames = {file.name for file in variant.files}
    if not ({"config.json", "tokenizer_config.json"} <= filenames) or not (
        {"tokenizer.json", "tokenizer.model"} & filenames
    ):
        return "SafeTensors import requires model config and tokenizer files"
    for file in variant.files:
        if not file.size:
            return f"Empty SafeTensors model member: {file.name}"
    weights = filenames - SAFETENSORS_SIDECARS
    if prefix := safetensors_shard_prefix(weights):
        if "model.safetensors.index.json" not in filenames:
            return "SafeTensors shards require a model index"
        if not safetensors_shards_complete(weights, prefix):
            return "Incomplete or inconsistent SafeTensors shard filenames"
    return ""


def _import_group(path: Path) -> tuple[str, str] | None:
    if path.suffix == ".gguf":
        split = re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.gguf", path.name)
        return ("gguf", split[1] if split else path.name)
    if path.suffix == ".rad":
        return ("rad", path.name)
    if path.suffix == ".safetensors" or path.name in SAFETENSORS_SIDECARS:
        return ("safetensors", "")
    if path.name in _MTP or re.fullmatch(r"mtp\.[A-Za-z0-9_.-]{1,240}\.bin", path.name):
        return ("strata-mtp", "")
    return None


def _is_mtp_record(path: Path) -> bool:
    if path.name not in _MTP:
        return False
    try:
        target, _ = snapshot_source(path)
        return stat.S_ISREG(target.lstat().st_mode)
    except FileNotFoundError:
        return False
    except Problem as error:
        if error.reason != Reason.INVALID:
            raise
        return False


def _import_folder_files(source: Path) -> tuple[tuple[Path, ...], os.stat_result | None]:
    files: list[Path] = []
    for path in source.iterdir():
        if len(files) >= 4096:
            raise Problem(Reason.BLOCKED, "Select a smaller model directory")
        files.append(path)
    tensor_root = source / "tensors"
    if tensor_root not in files or not any(_is_mtp_record(path) for path in files):
        return tuple(files), None
    tensor_stat = tensor_root.lstat()
    if not stat.S_ISDIR(tensor_stat.st_mode) or tensor_root.resolve() != tensor_root:
        raise Problem(Reason.INVALID, "Expected a local tensor directory")
    for path in tensor_root.iterdir():
        if len(files) >= 4096:
            raise Problem(Reason.BLOCKED, "Select a smaller model directory")
        if _import_group(path) != ("strata-mtp", "") or path.name in _MTP or path.is_dir():
            raise Problem(Reason.INVALID, "Unexpected entry in Strata tensor directory")
        files.append(path)
    return tuple(files), tensor_stat


def _check_directory(path: Path, before: os.stat_result) -> None:
    after = path.lstat()
    if before.st_ctime_ns != after.st_ctime_ns or not os.path.samestat(before, after):
        raise Problem(Reason.CHANGED, "Directory changed during inspection")


def discover_import(
    paths: tuple[Path, ...], *, pins: AssetPins | None = None, mtp: MTPReader | None = None
) -> Discovery:
    """Inspect complete model sets without hashing ordinary weights."""
    if not paths or len(paths) > 4096:
        raise Problem(Reason.INVALID, "Select a model folder or up to 4096 files")
    source = paths[0] if len(paths) == 1 else paths[0].parent
    try:
        for path in paths:
            if path == Path("/"):
                raise Problem(Reason.INVALID, "Select a canonical local model path")
            snapshot_source(path)
        folder = len(paths) == 1 and source.is_dir()
        before = source.stat() if folder else None
        groups: dict[tuple[str, str], list[tuple[Path, str]]] = {}
        blockers: list[str] = []
        invalid_rad = 0
        seen: set[Path] = set()
        entries, tensor_stat = _import_folder_files(source) if folder else (paths, None)
        for path in entries:
            key = _import_group(path)
            if folder and (key is None or (key[0] != "gguf" and path.is_dir())):
                continue
            if path.is_symlink():
                try:
                    snapshot_source(path)
                except FileNotFoundError:
                    if not folder:
                        raise
                    blockers.append(f"Snapshot link target missing: {path.name}")
                    continue
                except Problem as error:
                    if not folder or error.reason != Reason.INVALID:
                        raise
                    blockers.append(f"Symbolic link excluded: {path.name}")
                    continue
            if path in seen or key is None or path.is_dir():
                raise Problem(Reason.INVALID, "Select distinct model files")
            seen.add(path)
            groups.setdefault(key, []).append((path, path.name))
        variants: list[Variant] = []
        names: list[CandidateName] = []
        identities: set[tuple[int, int]] = set()
        for (expected_format, _), members in sorted(groups.items()):
            if len({name for _, name in members}) != len(members):
                raise Problem(Reason.INVALID, "Model member names must be unique")
            is_safe = expected_format == "safetensors"
            if is_safe and folder and not any(path.suffix == ".safetensors" for path, _ in members):
                continue
            if expected_format == "strata-mtp" and not set(_MTP) <= {name for _, name in members}:
                blockers.append("Incomplete tensor records")
                continue
            try:
                result = _assemble(
                    source,
                    members,
                    checksum=False,
                    hash_tokenizers=is_safe,
                    import_pins=pins,
                    mtp=mtp,
                    snapshot_links=True,
                )
                if any(variant.format != expected_format for variant in result.scan.variants):
                    raise Problem(Reason.INVALID, f"Expected a {expected_format} model file")
            except Problem as error:
                if error.reason == Reason.BLOCKED:
                    blockers.append(error.detail)
                    continue
                if folder and expected_format == "rad" and error.reason == Reason.INVALID:
                    if invalid_rad < _RAD_EXCLUSIONS_SHOWN:
                        basename = members[0][1]
                        label = basename if basename.isprintable() else ascii(basename)
                        blockers.append(f"Invalid RAD candidate {label}: {error.detail}")
                    invalid_rad += 1
                    continue
                if not (folder and is_safe and variants and error.reason == Reason.INVALID):
                    raise
                blockers.append(f"Invalid SafeTensors candidate: {error.detail}")
                continue
            member_paths = {str(path) for path, _ in members}
            for variant, name in zip(result.scan.variants, result.names, strict=True):
                if expected_format == "safetensors" and (blocker := _safetensors_blocker(variant)):
                    blockers.append(blocker)
                    continue
                for file in variant.files:
                    if file.path not in member_paths:
                        raise Problem(Reason.CHANGED, "Model source left the selected directory")
                    identity = (file.device, file.inode)
                    if identity in identities:
                        raise Problem(Reason.INVALID, "Aliased model files")
                    identities.add(identity)
                if expected_format == "gguf" and len(variant.files) > 1:
                    shard = re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.gguf", variant.files[0].name)
                    if shard is None or any(
                        file.name != f"{shard[1]}-{index:05}-of-{len(variant.files):05}.gguf"
                        for index, file in enumerate(variant.files, 1)
                    ):
                        raise Problem(
                            Reason.INVALID, "GGUF shard filenames disagree with their headers"
                        )
                variants.append(variant)
                names.append(name)
            blockers.extend(result.scan.blockers)
        if invalid_rad > _RAD_EXCLUSIONS_SHOWN:
            omitted = invalid_rad - _RAD_EXCLUSIONS_SHOWN
            blockers.append(f"{omitted} more invalid RAD candidates excluded")
        if before is not None:
            _check_directory(source, before)
        if tensor_stat is not None:
            _check_directory(source / "tensors", tensor_stat)
        if not variants and not blockers:
            blockers.append("No supported model files found")
        return Discovery(Scan(str(source), tuple(variants), 0, tuple(blockers)), tuple(names))
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Model source missing") from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Model source inaccessible") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Could not inspect local model") from exc


def discover_imported(
    directory: Path,
    members: tuple[tuple[str, str], ...],
    *,
    pins: AssetPins | None = None,
    mtp: MTPReader | None = None,
) -> Discovery:
    """Read the exact library members; the library separately verifies link targets."""
    result = _assemble(
        directory,
        [(Path(link) if link else directory / name, name) for name, link in members],
        hash_tokenizers=True,
        import_pins=pins,
        mtp=mtp,
        checksum=False,
    )
    for variant in result.scan.variants:
        if variant.format == "safetensors" and (blocker := _safetensors_blocker(variant)):
            scan = replace(result.scan, variants=(), blockers=(*result.scan.blockers, blocker))
            return Discovery(scan, ())
    return result


def manifest(path: Path) -> tuple[PinnedFile, ...]:
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise Problem(Reason.INVALID, "Select a canonical manifest path")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Problem(Reason.INVALID, "Not a regular manifest")
            return read_manifest(stream.read((1 << 20) + 1))
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect source manifest") from exc


def inspect_blobs(
    source: Path,
    directory: Path,
    files: tuple[PinnedFile, ...],
    *,
    mtp: MTPReader | None = None,
) -> Scan:
    try:
        paths = [(directory / f.sha256, f.name) for f in files]
        scan = _assemble(source, paths, external=False, mtp=mtp).scan
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect acquired files") from exc
    actual = {(f.name, f.sha256, f.size) for v in scan.variants for f in v.files}
    if actual != {(f.name, f.sha256, f.size) for f in files} or scan.blockers:
        raise Problem(Reason.FAILED, "Model set incomplete, changed or unsupported")
    return scan
