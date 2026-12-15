"""Assemble an offline launcher kit. Authenticate the printed digest independently."""

import argparse
import hashlib
import http.client
import os
import re
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.schema import MAX_SCHEMA, MIN_SCHEMA, WRITER_SCHEMA
from llm_recipes.infrastructure.releases import _files, distribution

ROOT = Path(__file__).resolve().parents[1]
_REQUIREMENTS = "requirements-runtime.txt"
_HOST = "files.pythonhosted.org"
_PACKAGE_PATH = r"/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/"
_VERSION = r"[a-zA-Z0-9][a-zA-Z0-9_.+]{0,79}"
_PIN = re.compile(rf"([a-z0-9]+(?:-[a-z0-9]+)*)==({_VERSION})")
_MAX_ARCHIVE = 32 << 20
_MAX_RELEASE = 64 << 20
_MAX_FILES = 64


@dataclass(frozen=True)
class _Wheel:
    filename: str
    path: str
    size: int
    digest: str


def _requirements() -> bytes:
    exported = subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--offline",
            "--no-config",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
        ],
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
    with _files.directory(ROOT) as root:
        raw = _files.read(root, _REQUIREMENTS, 1 << 20)
    if exported.stdout != raw:
        raise Problem(Reason.CHANGED, "Runtime requirements differ from the locked export")
    return raw


def _wheels(requirements: bytes) -> list[_Wheel]:
    with _files.directory(ROOT) as root:
        packages = tomllib.loads(_files.read(root, "uv.lock", 1 << 20).decode())["package"]
    wheels: list[_Wheel] = []
    for line in requirements.decode().replace("\\\n", " ").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement, *hashes = line.split()
        pin = _PIN.fullmatch(requirement)
        if not pin or pin[1] == "llm-recipes":
            raise Problem(Reason.INVALID, "Expected exact runtime pins")
        name, version = pin.groups()
        filename = f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
        (package,) = (p for p in packages if p["name"] == name and p["version"] == version)
        (wheel,) = (w for w in package["wheels"] if w["url"].endswith(f"/{filename}"))
        url, size, digest = wheel["url"], wheel["size"], wheel["hash"]
        path = url.removeprefix(f"https://{_HOST}")
        if (
            not url.startswith(f"https://{_HOST}/")
            or not re.fullmatch(_PACKAGE_PATH + re.escape(filename), path)
            or not re.fullmatch("sha256:[0-9a-f]{64}", digest)
            or f"--hash={digest}" not in hashes
            or type(size) is not int
            or not 0 < size <= _MAX_ARCHIVE
        ):
            raise Problem(Reason.INVALID, "Invalid locked runtime wheel")
        wheels.append(_Wheel(filename, path, size, digest.removeprefix("sha256:")))
    return wheels


def _fetch(wheel: _Wheel) -> bytes:
    connection = http.client.HTTPSConnection(_HOST, timeout=30)
    try:
        connection.request("GET", wheel.path)
        response = connection.getresponse()
        if response.status != 200:
            raise Problem(Reason.UNAVAILABLE, "Wheel download failed")
        return response.read(wheel.size + 1)
    finally:
        connection.close()


def _publish(output: Path, version: str, files: dict[str, bytes]) -> str:
    manifest = canonical(
        {
            "schema": 1,
            "version": version,
            "minimum": MIN_SCHEMA,
            "maximum": MAX_SCHEMA,
            "writer": WRITER_SCHEMA,
            "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()},
        }
    ).encode()
    digest = hashlib.sha256(manifest).hexdigest()
    with TemporaryDirectory(dir=output.parent) as directory:
        kit = Path(directory) / "kit"
        kit.mkdir(mode=0o700)
        for name, raw in files.items():
            _files.create(kit / name, raw)
        _files.create(kit / "release.json", manifest)
        distribution.inspect(kit, digest)
        # Reserve a new empty directory: rename alone would replace an existing empty kit.
        output.mkdir(mode=0o700)
        kit.rename(output)
    return digest


def _assemble(dist: Path, output: Path, wheelhouse: Path | None) -> str:
    with _files.directory(output.parent):
        if os.path.lexists(output):
            raise FileExistsError(output)
    with _files.directory(ROOT) as root:
        project = tomllib.loads(_files.read(root, "pyproject.toml", 1 << 20).decode())["project"]
    version = project["version"]
    if not re.fullmatch(_VERSION, version):
        raise Problem(Reason.INVALID, "Invalid launcher version")
    prefix = f"llm_recipes-{version}"
    files = {_REQUIREMENTS: _requirements()}
    with _files.directory(dist) as parent:
        for name in (f"{prefix}.tar.gz", f"{prefix}-py3-none-any.whl"):
            files[name] = _files.read(parent, name, _MAX_ARCHIVE)
    wheels = _wheels(files[_REQUIREMENTS])
    size = sum(wheel.size for wheel in wheels) + sum(map(len, files.values()))
    if len(wheels) + len(files) > _MAX_FILES or size > _MAX_RELEASE:
        raise Problem(Reason.INVALID, "Release exceeds size limits")
    for wheel in wheels:
        if wheelhouse is None:
            raw = _fetch(wheel)
        else:
            with _files.directory(wheelhouse) as parent:
                raw = _files.read(parent, wheel.filename, wheel.size)
        if len(raw) != wheel.size or hashlib.sha256(raw).hexdigest() != wheel.digest:
            raise Problem(Reason.CHANGED, "Runtime wheel differs from lock")
        files[wheel.filename] = raw
    return _publish(output, version, files)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--dist", type=Path, required=True, help="uv build output directory")
    parser.add_argument("--output", type=Path, required=True, help="new release directory")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--wheelhouse", type=Path, help="directory of locked runtime wheels")
    source.add_argument("--fetch", action="store_true", help="fetch only locked wheels over HTTPS")
    args = parser.parse_args(argv)
    try:
        wheelhouse = None if args.fetch else args.wheelhouse.absolute()
        digest = _assemble(args.dist.absolute(), args.output.absolute(), wheelhouse)
    except FileExistsError:
        parser.error("Release output already exists")
    except subprocess.SubprocessError:
        parser.error("Offline uv export failed")
    except Problem as exc:
        parser.error(exc.detail)
    except OSError, http.client.HTTPException:
        parser.error("Cannot read, fetch or write release files")
    except ValueError, KeyError, TypeError, AttributeError:
        parser.error("Invalid project metadata or missing unique locked py3-none-any wheel")
    print(digest)


if __name__ == "__main__":
    main()
