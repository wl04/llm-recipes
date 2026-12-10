import gzip
import hashlib
import io
import json
import tarfile
import urllib.request

import pytest
from exllamav3_release import inspect_source_archive
from upstream_release import IncompatibleRelease


def exllamav3_archive(
    *,
    python: str = ">=3.10.11",
    torch: str = "torch>=2.6.0",
    build_requires: tuple[str, ...] = ("setuptools>=77", "wheel", "ninja"),
    dependencies: tuple[str, ...] = ("rich", "triton-windows; platform_system == 'Windows'"),
    eval_requires: tuple[str, ...] = ("human_eval==1.0.3",),
) -> bytes:
    pyproject = f"""\
[build-system]
build-backend = "setuptools.build_meta"
requires = {json.dumps(build_requires)}

[project]
name = "exllamav3"
dynamic = ["version"]
requires-python = {json.dumps(python)}
dependencies = {json.dumps((torch, *dependencies))}

[project.optional-dependencies]
eval = {json.dumps(eval_requires)}
"""
    return source_archive(
        {
            "pyproject.toml": pyproject,
            "exllamav3/__init__.py": "",
            "setup.py": "from setuptools import setup\nsetup()\n",
        }
    )


def source_archive(files: dict[str, str]) -> bytes:
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w:gz") as archive:
        for name, source in files.items():
            payload = source.encode()
            member = tarfile.TarInfo(f"exllamav3-revision/{name}")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    return result.getvalue()


def test_inspect_accepts_legacy_literal_setup_without_running_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = source_archive(
        {
            "setup.py": (
                "from setuptools import setup\n"
                "setup(name='exllamav3', python_requires='>=3.10', "
                "install_requires=['torch>=2.6'])\n"
            ),
            "exllamav3/__init__.py": "raise AssertionError('must not import source')\n",
        }
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kw: io.BytesIO(archive))

    digest = inspect_source_archive("https://example.invalid/archive", "3.12", "2.15.0")

    assert digest == hashlib.sha256(archive).hexdigest()


def test_inspect_refuses_damaged_tar_when_gzip_is_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    archive = gzip.compress(gzip.decompress(exllamav3_archive()).rstrip(b"\0") + b"\0" * 512)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kw: io.BytesIO(archive))

    with pytest.raises(ValueError, match="Invalid ExLlamaV3 source archive") as corrupt:
        inspect_source_archive("https://example.invalid/archive", "3.12", "2.15.0")

    assert not isinstance(corrupt.value, IncompatibleRelease)


def test_inspect_refuses_dynamic_legacy_pins_without_executing_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = source_archive(
        {
            "setup.py": (
                "from setuptools import setup\n"
                "setup(name='exllamav3', python_requires=input(), install_requires=['torch'])\n"
            ),
            "exllamav3/__init__.py": "",
        }
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kw: io.BytesIO(archive))

    with pytest.raises(ValueError, match=r"setup\.py has dynamic pins") as unsupported:
        inspect_source_archive("https://example.invalid/archive", "3.12", "2.15.0")

    assert not isinstance(unsupported.value, IncompatibleRelease)


def test_inspect_refuses_invalid_build_metadata_before_classifying_incompatibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = source_archive(
        {
            "pyproject.toml": (
                '[build-system]\nbuild-backend = "setuptools.build_meta"\n'
                '[project]\nname = "exllamav3"\n'
                'requires-python = ">=3.13"\ndependencies = ["torch"]\n'
            ),
            "exllamav3/__init__.py": "",
        }
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kw: io.BytesIO(archive))

    with pytest.raises(ValueError, match=r"Invalid ExLlamaV3 build-system\.requires") as corrupt:
        inspect_source_archive("https://example.invalid/archive", "3.12", "2.15.0")

    assert not isinstance(corrupt.value, IncompatibleRelease)


@pytest.mark.parametrize(
    "requirement",
    [
        "rich=>1",
        "rich[extra]",
        "rich @ https://example.invalid/wheel",
        "rich; platform_system == 'Windows\"",
        "rich; python_version < '3.12'",
    ],
)
def test_inspect_refuses_unverifiable_non_torch_requirement_with_compatible_python(
    monkeypatch: pytest.MonkeyPatch, requirement: str
) -> None:
    archive = exllamav3_archive(dependencies=(requirement,))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kw: io.BytesIO(archive))

    with pytest.raises(ValueError, match=r"Unsupported ExLlamaV3 project\.dependencies"):
        inspect_source_archive("https://example.invalid/archive", "3.12", "2.15.0")
