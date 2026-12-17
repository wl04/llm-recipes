"""Authenticate, stage and verify local launcher releases without activating them."""

import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import document, fields, positive_integer

from . import _archives, _files, _install

_MANIFEST = "release.json"
_REQUIREMENTS = "requirements-runtime.txt"
_FIELDS = {"schema", "version", "minimum", "maximum", "writer", "files"}
_VERSION = r"[a-zA-Z0-9][a-zA-Z0-9_.+]{0,79}"
_PIN = re.compile(rf"([a-z0-9]+(?:[-_][a-z0-9]+)*)==({_VERSION})")
_HASH = re.compile("[0-9a-f]{64}")
_MAX_FILES = 64
_MAX_RELEASE = 64 << 20
_MAX_DOCUMENT = 1 << 20


@dataclass(frozen=True, slots=True)
class Release:
    """Exact launcher identity and supported database schemas."""

    version: str
    digest: str
    minimum: int
    maximum: int
    writer: int


@contextmanager
def _boundary() -> Iterator[None]:
    try:
        yield
    except FileExistsError as exc:
        raise Problem(Reason.CONFLICT, "Release destination already exists") from exc
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Release file or staging tool missing") from exc
    except (ValueError, RecursionError) as exc:
        raise Problem(Reason.INVALID, "Invalid release data") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot read or stage release") from exc


def _manifest(raw: bytes, expected: str) -> tuple[Release, dict[str, str]]:
    if hashlib.sha256(raw).hexdigest() != expected:
        raise Problem(Reason.CHANGED, "Release manifest does not match trusted digest")
    record = fields(document(raw), _FIELDS, "release")
    version = record["version"]
    minimum = positive_integer(record["minimum"], "minimum")
    maximum = positive_integer(record["maximum"], "maximum")
    writer = positive_integer(record["writer"], "writer")
    files = record["files"]
    if (
        positive_integer(record["schema"], "schema") != 1
        or not isinstance(version, str)
        or not re.fullmatch(_VERSION, version)
        or not minimum <= writer <= maximum
        or not isinstance(files, dict)
        or len(files) > _MAX_FILES
        or not all(isinstance(value, str) and _HASH.fullmatch(value) for value in files.values())
    ):
        raise Problem(Reason.INVALID, "Invalid release manifest")
    return Release(version, expected, minimum, maximum, writer), files


def _pins(raw: bytes, files: dict[str, str]) -> dict[str, str]:
    """Accept exact exported pins and hashes only. Never pass requirements text to uv."""
    versions: dict[str, str] = {}
    for line in raw.decode().replace("\\\n", " ").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement, *hashes = line.split()
        pin = _PIN.fullmatch(requirement)
        if not pin or not all(re.fullmatch("--hash=sha256:[0-9a-f]{64}", h) for h in hashes):
            raise Problem(Reason.INVALID, "Expected exact runtime pins and hashes")
        name = pin[1].replace("-", "_")
        version = pin[2]
        filename = f"{name}-{version}-py3-none-any.whl"
        if (
            name in versions
            or name == "llm_recipes"
            or filename not in files
            or f"--hash=sha256:{files[filename]}" not in hashes
        ):
            raise Problem(Reason.INVALID, "Runtime wheel does not match pin and hash")
        versions[name] = version
    return versions


def _snapshot(source: Path, expected: str) -> tuple[Release, dict[str, bytes], dict[str, str]]:
    with _files.directory(source) as parent:
        raw = _files.read(parent, _MANIFEST, _MAX_DOCUMENT)
        release, files = _manifest(raw, expected)
        contents = {_MANIFEST: raw}
        remaining = _MAX_RELEASE

        def capture(name: str, limit: int) -> bytes:
            nonlocal remaining
            data = _files.read(parent, name, min(remaining, limit))
            if hashlib.sha256(data).hexdigest() != files.get(name):
                raise Problem(Reason.CHANGED, "Release file does not match manifest")
            remaining -= len(data)
            contents[name] = data
            return data

        versions = _pins(capture(_REQUIREMENTS, _MAX_DOCUMENT), files)
        versions["llm_recipes"] = release.version
        sdist = f"llm_recipes-{release.version}.tar.gz"
        wheels = {f"{name}-{v}-py3-none-any.whl": (name, v) for name, v in versions.items()}
        if files.keys() != {_REQUIREMENTS, sdist, *wheels}:
            raise Problem(Reason.INVALID, "Unexpected release inventory")
        with os.scandir(parent) as entries:
            if any(item.name not in files and item.name != _MANIFEST for item in entries):
                raise Problem(Reason.INVALID, "Unlisted file in release directory")
        expanded = _archives.sdist(capture(sdist, 32 << 20), release.version)
        installed: set[str] = set()
        for filename, (name, version) in wheels.items():
            raw = capture(filename, 32 << 20)
            expanded = _archives.wheel(raw, name, version, expanded, installed)
    return release, contents, versions


def inspect(source: Path, expected: str) -> Release:
    """Validate the flat release against an independently trusted manifest SHA-256."""
    with _boundary():
        return _snapshot(source, expected)[0]


def stage(
    source: Path,
    expected: str,
    destination: Path,
    uv: Path,
    *,
    authorize: Callable[[Release], None] | None = None,
) -> Release:
    """Install at the final physical path. Never reuse an incomplete destination."""
    with _boundary():
        if not uv.is_absolute() or not uv.is_file():
            raise Problem(Reason.INVALID, "Expected an absolute uv executable")
        if destination.is_relative_to(source):
            raise Problem(Reason.INVALID, "Release destination must be outside the source")
        release, contents, versions = _snapshot(source, expected)
        if authorize:
            authorize(release)
        with _files.directory(destination.parent) as parent:
            os.mkdir(destination.name, mode=0o700, dir_fd=parent)
        copy = destination / "release"
        copy.mkdir(mode=0o700)
        for name, data in contents.items():
            _files.create(copy / name, data)
        _install.install(destination, uv, versions)
        _files.create(destination / "seal", _files.seal(destination, expected))
        return release


def verify(destination: Path, expected: str) -> Release:
    """Check local evidence and the trusted digest without executing installed code."""
    with _boundary(), _files.directory(destination) as parent:
        info = os.stat("seal", dir_fd=parent, follow_symlinks=False)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise Problem(Reason.INVALID, "Unsafe release seal")
        if _files.read(parent, "seal", 64) != _files.seal(destination, expected):
            raise Problem(Reason.CHANGED, "Staged release differs from private seal")
        with _files.directory(destination / "release") as copy:
            return _manifest(_files.read(copy, _MANIFEST, _MAX_DOCUMENT), expected)[0]
