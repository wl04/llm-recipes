"""Bounded inspection of authenticated pure Python distributions, without extraction."""

import configparser
import gzip
import io
import stat
import tarfile
import zipfile
import zlib
from email.parser import BytesHeaderParser

from llm_recipes.domain.contracts import Problem, Reason

_MAX_EXPANDED = 128 << 20
_MAX_MEMBERS = 16_384
_MAX_METADATA = 1 << 20


def _require(condition: bool) -> None:
    if not condition:
        raise Problem(Reason.INVALID, "Invalid or unsafe distribution archive")


def _member(name: str, directory: bool, seen: set[str]) -> str:
    path = name.removesuffix("/") if directory else name
    _require(
        len(seen) < _MAX_MEMBERS
        and len(path) <= 1024
        and path.isprintable()
        and "\\" not in path
        and ":" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
        and path not in seen
    )
    seen.add(path)
    return path


def _identity(raw: bytes, name: str, version: str) -> None:
    headers = BytesHeaderParser().parsebytes(raw)
    names = headers.get_all("Name", [])
    _require(
        len(names) == 1
        and str(names[0]).lower().replace("-", "_") == name
        and headers.get_all("Version", []) == [version]
    )


def _launcher_entry(raw: bytes) -> None:
    entries = configparser.ConfigParser(interpolation=None)
    entries.read_string(raw.decode())
    target = entries.get("console_scripts", "llm-recipes", fallback="")
    _require(target == "llm_recipes.cli:main")


def _wheel_member(item: zipfile.ZipInfo, info: str, seen: set[str]) -> str:
    path = _member(item.orig_filename, item.is_dir(), seen)
    kind = stat.S_IFMT(item.external_attr >> 16)
    root = path.partition("/")[0]
    # Pure wheels must not remap payloads into scripts or other installation paths.
    _require(
        item.filename == item.orig_filename
        and kind in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)
        and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        and not item.flag_bits & 1
        and (not item.is_dir() or item.file_size == 0)
        and (not root.endswith(".dist-info") or root == info)
        and not root.endswith(".data")
    )
    return path


def wheel(raw: bytes, name: str, version: str, remaining: int, installed: set[str]) -> int:
    """Check ZIP records, local headers and CRCs against the shared extraction budget."""
    seen: set[str] = set()
    info = f"{name}-{version}.dist-info"
    required = {f"{info}/METADATA", f"{info}/WHEEL", f"{info}/RECORD"}
    if name == "llm_recipes":
        required.update({"llm_recipes/__main__.py", f"{info}/entry_points.txt"})
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for item in archive.infolist():
                path = _wheel_member(item, info, seen)
                _require(path not in installed and len(installed) < _MAX_MEMBERS)
                remaining -= item.file_size
                _require(remaining >= 0 and item.file_size <= 32 << 20)
                contents = archive.read(item)
                _require(len(contents) == item.file_size)
                if item.is_dir():
                    continue
                installed.add(path)
                if path not in required:
                    continue
                required.remove(path)
                _require(len(contents) <= _MAX_METADATA)
                if path == f"{info}/METADATA":
                    _identity(contents, name, version)
                elif path == f"{info}/WHEEL":
                    headers = BytesHeaderParser().parsebytes(contents)
                    _require(headers.get_all("Tag", []) == ["py3-none-any"])
                elif path == f"{info}/entry_points.txt":
                    _launcher_entry(contents)
    except (
        zipfile.BadZipFile,
        NotImplementedError,
        EOFError,
        zlib.error,
        configparser.Error,
    ) as exc:
        raise Problem(Reason.INVALID, "Invalid release wheel") from exc
    _require(not required)
    return remaining


def sdist(raw: bytes, version: str) -> int:
    """Bound the decompressed TAR itself, including extended headers and padding."""
    seen: set[str] = set()
    root = f"llm_recipes-{version}"
    metadata = f"{root}/PKG-INFO"
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
            unpacked = compressed.read(_MAX_EXPANDED + 1)
        _require(len(unpacked) <= _MAX_EXPANDED)
        with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as archive:
            for item in archive:
                path = _member(item.name, item.isdir(), seen)
                _require(
                    ((item.isdir() and item.size == 0) or (item.isreg() and not item.issparse()))
                    and (path.startswith(root + "/") or (path == root and item.isdir()))
                    and 0 <= item.size <= 32 << 20
                )
                if path == metadata:
                    _require(item.isreg() and item.size <= _MAX_METADATA)
                    _identity(
                        unpacked[item.offset_data : item.offset_data + item.size],
                        "llm_recipes",
                        version,
                    )
            _require(metadata in seen and not unpacked[archive.offset :].strip(b"\0"))
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise Problem(Reason.INVALID, "Invalid release source distribution") from exc
    return _MAX_EXPANDED - len(unpacked)
