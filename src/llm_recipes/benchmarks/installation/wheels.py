"""Verify the operator build against Git blobs and the binary dependency against PyPI."""

import base64
import hashlib
import io
import re
import stat
import zlib
from email.parser import BytesHeaderParser
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from llm_recipes.domain.contracts import Problem, Reason, digest

VERSION = "26.12.1.1"
REVISION = "2e6e42a0d8257c3777d11a6e98a6697edad3d822"
TREE = "f32b1ea0c61134a591eebcb32d542297b4840d191ac58080aeb3b2510500fd0a"
TOOL = f"betterbench-{VERSION}-py3-none-any.whl"
NUMPY = "numpy-2.5.5-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl"
NUMPY_SHA256 = "c48960d420e90cf305cb1fde0d4e6082cc90512cda87a9acf0b6e04e91cf4abe"
INFO = f"betterbench-{VERSION}.dist-info"
RECORD = f"{INFO}/RECORD"
LIMITS = {TOOL: 8 << 20, NUMPY: 32 << 20}


def _invalid() -> Problem:
    return Problem(Reason.INVALID, "Expected the pinned BetterBench build and NumPy binary wheels")


def _unpack(raw: bytes, count: int, limit: int, *, directories: bool = False) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    with ZipFile(io.BytesIO(raw)) as archive:
        if len(archive.infolist()) > count:
            raise _invalid()
        for item in archive.infolist():
            if directories and item.is_dir():
                continue
            name = item.filename
            limit -= item.file_size
            if (
                limit < 0
                or not name.isprintable()
                or name != item.orig_filename
                or "\\" in name
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or name.endswith(".pth")
                or name in files
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or item.flag_bits & 1
            ):
                raise _invalid()
            files[name] = archive.read(item)
            if len(files[name]) != item.file_size:
                raise _invalid()
    return files


def _metadata(files: dict[str, bytes]) -> None:
    for name, body in files.items():
        if name.startswith("betterbench/"):
            continue
        if len(body) > 512 << 10 or name not in {
            f"{INFO}/METADATA",
            f"{INFO}/WHEEL",
            f"{INFO}/entry_points.txt",
            f"{INFO}/licenses/LICENSE",
            RECORD,
        }:
            raise _invalid()
    parser = BytesHeaderParser()
    metadata = parser.parsebytes(files[f"{INFO}/METADATA"])
    wheel = parser.parsebytes(files[f"{INFO}/WHEEL"])
    requirements = metadata.get_all("Requires-Dist", [])
    if (
        metadata.defects
        or wheel.defects
        or metadata.get_all("Name") not in (["betterbench"], ["BetterBench"])
        or metadata.get_all("Version") != [VERSION]
        or metadata.get_all("Requires-Python") != [">=3.10"]
        or metadata.get_all("License-Expression", []) + metadata.get_all("License", [])
        != ["Apache-2.0"]
        or requirements.count("numpy>=1.24") != 1
        or len(requirements) > 2
        or any(
            not isinstance(value, str)
            or (
                value != "numpy>=1.24"
                and not re.fullmatch(r"""pytest(?:>=[\d.]+)?;\s*extra == (?:'dev'|"dev")""", value)
            )
            for value in requirements
        )
        or wheel.get_all("Wheel-Version") != ["1.0"]
        or wheel.get_all("Root-Is-Purelib") != ["true"]
        or wheel.get_all("Tag") != ["py3-none-any"]
        or not re.fullmatch(
            rb"\[console_scripts\]\r?\nbetterbench *= *betterbench\.cli:main\s*",
            files[f"{INFO}/entry_points.txt"],
        )
    ):
        raise _invalid()
    expected = [f"{RECORD},,"]
    for name, body in files.items():
        if name != RECORD:
            checksum = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode().rstrip("=")
            expected.append(f"{name},sha256={checksum},{len(body)}")
    if sorted(files[RECORD].decode().splitlines()) != sorted(expected):
        raise _invalid()


def _git_blob(body: bytes) -> str:
    # Git object IDs use SHA-1; the tree and both archives are pinned with SHA-256.
    raw = f"blob {len(body)}\0".encode() + body
    return hashlib.new("sha1", raw, usedforsecurity=False).hexdigest()


def verify(archives: dict[str, bytes]) -> dict[str, bytes]:
    """Return only files whose paths and contents are authenticated independently of RECORD."""
    if hashlib.sha256(archives[NUMPY]).hexdigest() != NUMPY_SHA256:
        raise _invalid()
    try:
        files = _unpack(archives[TOOL], 30, 32 << 20)
        _metadata(files)
        blobs = [
            (name, _git_blob(body))
            for name, body in files.items()
            if name.startswith("betterbench/")
        ]
        if len(blobs) != 25 or digest(sorted(blobs)) != TREE:
            raise _invalid()
        numpy = _unpack(archives[NUMPY], 4096, 128 << 20, directories=True)
        if not all(
            name.startswith(("numpy/", "numpy.libs/", "numpy-2.5.5.dist-info/")) for name in numpy
        ):
            raise _invalid()
    except (BadZipFile, KeyError, EOFError, ValueError, RuntimeError, zlib.error) as error:
        raise _invalid() from error
    return files | numpy


def stage_build(path: Path, files: dict[str, bytes]) -> None:
    """Do not pass operator-controlled ZIP headers, attributes or extra fields to uv."""
    with ZipFile(path, "x") as archive:
        for name, body in files.items():
            if name.startswith(("betterbench/", f"{INFO}/")):
                archive.writestr(name, body)
