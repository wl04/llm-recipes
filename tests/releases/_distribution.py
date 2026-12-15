"""Synthetic launcher and dependency with no external build or index access."""

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

VERSION = "0.2.0.dev0"
PROJECT = f"llm_recipes-{VERSION}"
WHEEL = f"{PROJECT}-py3-none-any.whl"
SDIST = f"{PROJECT}.tar.gz"
RUNTIME = "sample_lib-1.0-py3-none-any.whl"
REQUIREMENTS = "requirements-runtime.txt"
CLI = """import os, sys
from importlib.metadata import version
import sample_lib

def main(*, authority=None):
    assert not os.getenv("TEST_SECRET")
    assert not os.getenv("VIRTUAL_ENV")
    assert sys.flags.isolated and sys.dont_write_bytecode
    if sys.argv[1:] == ["--version"]:
        print("llm-recipes", version("llm-recipes"))
    elif sys.argv[1:] == ["--help"]:
        print("usage: llm-recipes")
    else:
        return 2
    return 0
"""


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def metadata(name: str, version: str) -> str:
    return f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\n"


def wheels(
    source: Path, *, cli: str = CLI, requires: str = "sample-lib==1.0", schema: str = ""
) -> None:
    for name, version in (("llm_recipes", VERSION), ("sample_lib", "1.0")):
        prefix = f"{name}-{version}"
        info = f"{prefix}.dist-info"
        headers = metadata(name.replace("_", "-"), version)
        with zipfile.ZipFile(source / f"{prefix}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{name}/__init__.py", "")
            if name == "llm_recipes":
                headers += f"Requires-Dist: {requires}\n"
                wheel.writestr(f"{name}/cli.py", cli)
                if schema:
                    wheel.writestr(f"{name}/infrastructure/database/schema.py", schema)
                wheel.writestr(
                    f"{name}/__main__.py", "from .cli import main\nraise SystemExit(main())"
                )
                wheel.writestr(
                    f"{info}/entry_points.txt",
                    "[console_scripts]\nllm-recipes = llm_recipes.cli:main\n",
                )
            wheel.writestr(f"{info}/METADATA", headers)
            wheel.writestr(
                f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            )
            names = [*wheel.namelist(), f"{info}/RECORD"]
            wheel.writestr(f"{info}/RECORD", "".join(f"{n},,\n" for n in names))
    digest = sha((source / RUNTIME).read_bytes())
    (source / REQUIREMENTS).write_text(
        f"sample-lib==1.0 \\\n    --hash=sha256:{'f' * 64} \\\n"
        f"    --hash=sha256:{digest}\n    # via llm-recipes\n"
    )


def sdist(source: Path, extra: tarfile.TarInfo | None = None, version: str = VERSION) -> None:
    with tarfile.open(source / SDIST, "w:gz") as archive:
        raw = metadata("llm-recipes", version).encode()
        info = tarfile.TarInfo(f"{PROJECT}/PKG-INFO")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        if extra is not None:
            archive.addfile(extra)


def manifest(source: Path, **changes: object) -> str:
    files = {p.name: sha(p.read_bytes()) for p in source.iterdir() if p.name != "release.json"}
    fields = {"schema": 1, "version": VERSION, "minimum": 1, "maximum": 3, "writer": 2}
    raw = json.dumps({**fields, "files": files, **changes}).encode()
    (source / "release.json").write_bytes(raw)
    return sha(raw)
