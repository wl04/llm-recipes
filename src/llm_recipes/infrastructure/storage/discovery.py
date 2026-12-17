"""Read the explicitly selected directory or file without adopting its contents."""

import hashlib
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.application.models.naming import CandidateName, Discovery, Reported, candidate_name
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Problem, Reason, Scalar
from llm_recipes.domain.json_input import document

from .blobs import require_external
from .metadata import LIMIT, Header, inspect_header, invalid

type MTPReader = Callable[[tuple[ModelFile, ...], bytes, bytes], Variant]
_MTP = ("mtp-inventory.json", "mtp-manifest.json")
_SUPPORT = frozenset(
    {
        "config.json",
        "quantization_config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "tokenizer.model",
        "special_tokens_map.json",
        "chat_template.jinja",
        "generation_config.json",
        "vocab.json",
        "merges.txt",
        "model.safetensors.index.json",
    }
)


@dataclass(frozen=True)
class _Part:
    file: ModelFile
    header: Header


def _target(path: Path) -> Path:
    if not path.is_symlink():
        if path.resolve(strict=True) != path:
            raise Problem(Reason.CHANGED, "Model directory changed")
        return path
    snapshot = path.parent
    if snapshot.parent.name != "snapshots" or not re.fullmatch("[0-9a-f]{40}", snapshot.name):
        raise Problem(Reason.INVALID, "Only pinned snapshot links are supported")
    blobs = snapshot.parent.parent / "blobs"
    link = path.readlink()
    target = Path(os.path.normpath(snapshot / link))
    if (
        target.parent not in (blobs, snapshot)
        or target.is_symlink()
        or target.resolve() != target
        or link not in (target, Path(os.path.relpath(target, snapshot)))
        or path.resolve(strict=True) != target
    ):
        raise Problem(Reason.INVALID, "Snapshot link leaves its approved root")
    return target


def _read(
    path: Path,
    name: str,
    *,
    external: bool,
    mtp_files: dict[str, bytes] | None = None,
    checksum: bool = True,
    allow_gguf: bool = True,
) -> tuple[ModelFile, Header | None, dict[str, object]] | Literal["gguf"] | None:
    if not allow_gguf and name.lower().endswith(".gguf"):
        return "gguf"
    target = _target(path)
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
        if not allow_gguf:
            if stream.read(4) == b"GGUF":
                return "gguf"
            stream.seek(0)
        if mtp_files is not None:
            header = None
            if name in _MTP:
                content = stream.read((1 << 20) + 1)
                if len(content) > 1 << 20:
                    raise invalid()
                mtp_files[name] = content
        elif name in _SUPPORT:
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
        after = os.fstat(fd)
        if (
            _target(path) != target
            or not os.path.samestat(after, target.lstat())
            or after.st_ctime_ns != before.st_ctime_ns
            or after.st_size != before.st_size
        ):
            raise Problem(Reason.CHANGED, "Model file changed during inspection")
    file = ModelFile(
        name,
        str(target),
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


def _has_mtp(paths: list[tuple[Path, str]], *, external: bool, allow_gguf: bool) -> bool:
    for path, name in paths:
        if name not in _MTP:
            continue
        if allow_gguf:
            return True
        if path.is_dir() and not path.is_symlink():
            continue
        manifest = _read(
            path, name, external=external, mtp_files={}, checksum=False, allow_gguf=False
        )
        if manifest != "gguf":
            return True
    return False


def _assemble(
    source: Path,
    paths: list[tuple[Path, str]],
    *,
    external: bool = True,
    mtp: MTPReader | None = None,
    checksum: bool = True,
    allow_gguf: bool = True,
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
    excluded_gguf = False
    index: dict[str, object] | None = None
    config: dict[str, object] = {}
    quantization: dict[str, object] | None = None
    mtp_bytes: dict[str, bytes] = {}
    mtp_files: dict[str, ModelFile] = {}
    has_mtp = _has_mtp(paths, external=external, allow_gguf=allow_gguf)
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
            checksum=checksum,
            allow_gguf=allow_gguf,
        )
        if result == "gguf":
            excluded_gguf = True
            continue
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
        if (
            not isinstance(mapping, dict)
            or not mapping
            or not all(
                isinstance(name, str)
                and name not in (".", "..")
                and Path(name).name == name
                and name
                and "\\" not in name
                for name in mapping.values()
            )
        ):
            raise invalid()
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
        if excluded_gguf:
            raise Problem(
                Reason.UNSUPPORTED, "Use Import GGUF or models import for local GGUF files"
            )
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


def discover_local(
    source: Path, *, mtp: MTPReader | None = None, allow_gguf: bool = True
) -> Discovery:
    try:
        if not source.is_absolute() or source.resolve(strict=True) != source or source == Path("/"):
            raise Problem(Reason.INVALID, "Select a canonical local model path")
        if not source.is_dir():
            return _assemble(source, [(source, source.name)], allow_gguf=allow_gguf)
        before = source.stat()
        paths: list[Path] = []
        for entry in source.iterdir():
            if len(paths) >= 4096:
                raise Problem(Reason.BLOCKED, "Select a smaller model directory")
            paths.append(entry)
        tensor_root = source / "tensors"
        nested = tensor_root in paths and _has_mtp(
            [(p, p.name) for p in paths], external=True, allow_gguf=allow_gguf
        )
        tensor_stat = None
        if nested:
            tensor_stat = tensor_root.lstat()
            if not stat.S_ISDIR(tensor_stat.st_mode) or tensor_root.resolve() != tensor_root:
                raise Problem(Reason.INVALID, "Expected a local tensor directory")
            for entry in tensor_root.iterdir():
                if len(paths) >= 4096 or not re.fullmatch(r"mtp\.[\w.-]+\.bin", entry.name):
                    raise invalid()
                paths.append(entry)
        scan = _assemble(source, [(p, p.name) for p in paths], mtp=mtp, allow_gguf=allow_gguf)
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


def discover_import(paths: tuple[Path, ...]) -> Discovery:
    """Observe complete, explicitly scoped GGUF sets without hashing weights."""
    if not paths or len(paths) > 4096:
        raise Problem(Reason.INVALID, "Select a GGUF folder or up to 4096 files")
    source = paths[0] if len(paths) == 1 else paths[0].parent
    try:
        for path in paths:
            if not path.is_absolute() or path.resolve(strict=True) != path or path == Path("/"):
                raise Problem(Reason.INVALID, "Select a canonical local model path")
        folder = len(paths) == 1 and source.is_dir()
        before = source.stat() if folder else None
        groups: dict[str, list[tuple[Path, str]]] = {}
        blockers: list[str] = []
        seen: set[Path] = set()
        for index, path in enumerate(source.iterdir() if folder else paths):
            if index >= 4096:
                raise Problem(Reason.BLOCKED, "Select a smaller model directory")
            if path.suffix != ".gguf" and folder:
                continue
            if path.is_symlink():
                blockers.append(f"Symbolic link excluded: {path.name}")
                continue
            if path in seen or path.suffix != ".gguf" or path.is_dir():
                raise Problem(Reason.INVALID, "Select distinct GGUF files")
            seen.add(path)
            split = re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.gguf", path.name)
            key = split[1] if split else path.name
            groups.setdefault(key, []).append((path, path.name))
        variants: list[Variant] = []
        names: list[CandidateName] = []
        identities: set[tuple[int, int]] = set()
        for _, members in sorted(groups.items()):
            result = _assemble(source, members, checksum=False)
            member_paths = {str(path) for path, _ in members}
            for variant in result.scan.variants:
                if variant.format != "gguf":
                    raise Problem(Reason.INVALID, "Expected a GGUF header")
                for file in variant.files:
                    if file.path not in member_paths:
                        raise Problem(Reason.CHANGED, "GGUF source left the selected directory")
                    identity = (file.device, file.inode)
                    if identity in identities:
                        raise Problem(Reason.INVALID, "Aliased model files")
                    identities.add(identity)
                if len(variant.files) > 1:
                    shard = re.fullmatch(r"(.+)-[0-9]{5}-of-[0-9]{5}\.gguf", variant.files[0].name)
                    if shard is None or any(
                        file.name != f"{shard[1]}-{index:05}-of-{len(variant.files):05}.gguf"
                        for index, file in enumerate(variant.files, 1)
                    ):
                        raise Problem(
                            Reason.INVALID, "GGUF shard filenames disagree with their headers"
                        )
            variants.extend(result.scan.variants)
            names.extend(result.names)
            blockers.extend(result.scan.blockers)
        if before is not None:
            after = source.stat()
            if before.st_ctime_ns != after.st_ctime_ns or not os.path.samestat(before, after):
                raise Problem(Reason.CHANGED, "Directory changed during inspection")
        if not groups:
            blockers.append("No GGUF files found; use the existing workflow for other formats")
        return Discovery(Scan(str(source), tuple(variants), 0, tuple(blockers)), tuple(names))
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Model source missing") from exc
    except PermissionError as exc:
        raise Problem(Reason.DENIED, "Model source inaccessible") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Could not inspect local model") from exc


def discover_imported(directory: Path, members: tuple[tuple[str, str], ...]) -> Discovery:
    """Read the exact library members; the library separately verifies link targets."""
    return _assemble(
        directory,
        [(Path(link) if link else directory / name, name) for name, link in members],
        checksum=False,
    )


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
    files: tuple[PinnedFile | ModelFile, ...],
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
