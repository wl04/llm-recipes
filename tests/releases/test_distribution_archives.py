"""Authenticated but internally inconsistent release archives."""

import zipfile
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.releases import distribution
from tests.releases import _distribution as fixture


def test_inspect_rejects_runtime_payload_that_overwrites_launcher_code(tmp_path: Path) -> None:
    fixture.wheels(tmp_path)
    fixture.sdist(tmp_path)
    runtime = tmp_path / fixture.RUNTIME
    original = fixture.sha(runtime.read_bytes())
    with zipfile.ZipFile(runtime, "a") as archive:
        archive.writestr("llm_recipes/cli.py", "")
    pins = tmp_path / fixture.REQUIREMENTS
    pins.write_text(pins.read_text().replace(original, fixture.sha(runtime.read_bytes())))
    digest = fixture.manifest(tmp_path)

    with pytest.raises(Problem):
        distribution.inspect(tmp_path, digest)


@pytest.mark.parametrize(
    ("member", "payload"),
    [
        ("entry_points.txt", b"[console_scripts]\nllm-recipes = unrelated.cli:main\n"),
        ("WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py2-none-any\n"),
        ("METADATA", b"Metadata-Version: 2.3\nName: unrelated\nVersion: 0.2.0.dev0\n"),
    ],
)
def test_inspect_rejects_launcher_identity_mismatch_in_wheel_metadata(
    tmp_path: Path, member: str, payload: bytes
) -> None:
    fixture.wheels(tmp_path)
    fixture.sdist(tmp_path)
    path = tmp_path / fixture.WHEEL
    with zipfile.ZipFile(path) as wheel:
        contents = {name: wheel.read(name) for name in wheel.namelist()}
    contents[f"{fixture.PROJECT}.dist-info/{member}"] = payload
    with zipfile.ZipFile(path, "w") as wheel:
        for name, raw in contents.items():
            wheel.writestr(name, raw)
    digest = fixture.manifest(tmp_path)

    with pytest.raises(Problem):
        distribution.inspect(tmp_path, digest)
