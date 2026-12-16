"""Check real wheel and sdist inventories without Git or local development data."""

import re
import shutil
import subprocess
import tarfile
import zipfile
from importlib.metadata import version
from pathlib import Path

import pytest

from scripts import check_distribution

PACKAGE = Path("src/llm_recipes")
PACKAGE_FILES = (
    "py.typed",
    "resources/interface.json",
    "tui/styles/shell.tcss",
    "cli.py",
    "resources/.hidden",
    "resources/.mypy_cache-notes/keep",
)
CACHE_FILES = (
    "tui/.mypy_cache/3.14/synthetic.json",
    "tui/.ruff_cache/synthetic",
    "tui/.pytest_cache/synthetic",
    "tui/__pycache__/synthetic.json",
    "tui/synthetic.pyc",
    "tui/synthetic.pyo",
)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for name in ("README.md", "LICENSE", "pyproject.toml"):
        shutil.copyfile(check_distribution.ROOT / name, checkout / name)
    for name in ("__init__.py", *PACKAGE_FILES):
        path = checkout / PACKAGE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    monkeypatch.setattr(check_distribution, "ROOT", checkout)
    return checkout


def _build(checkout: Path, output: Path, *artifacts: str) -> None:
    subprocess.run(
        ["uv", "build", "--offline", "--no-config", "--out-dir", output, *artifacts],
        cwd=checkout,
        check=True,
        timeout=30,
    )


def test_inventory_ignores_caches_when_building_archives(checkout: Path, tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    cache_bearing = tmp_path / "cache-bearing"
    expected_version = version("llm-recipes")
    _build(checkout, clean, "--wheel", "--sdist")
    check_distribution._inventory(clean, expected_version)
    marker = b"synthetic cache data"
    mtimes = {}
    for name in CACHE_FILES:
        path = checkout / PACKAGE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(marker)
        mtimes[path] = path.stat().st_mtime_ns

    _build(checkout, cache_bearing, "--wheel", "--sdist")

    check_distribution._inventory(clean, expected_version)
    check_distribution._inventory(cache_bearing, expected_version)
    for path, mtime in mtimes.items():
        assert path.read_bytes() == marker
        assert path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize(("artifact", "suffix"), [("--wheel", ".whl"), ("--sdist", ".tar.gz")])
@pytest.mark.parametrize("name", [*PACKAGE_FILES, "unexpected.py"])
def test_inventory_rejects_payload_mismatch_in_either_archive(
    checkout: Path, tmp_path: Path, artifact: str, suffix: str, name: str
) -> None:
    clean = tmp_path / "clean"
    mismatch = tmp_path / "mismatch"
    _build(checkout, clean, "--wheel", "--sdist")
    path = checkout / PACKAGE / name
    missing_from_archive = name in PACKAGE_FILES
    if missing_from_archive:
        path.unlink()
    else:
        path.touch()
    _build(checkout, mismatch, artifact)
    if missing_from_archive:
        path.touch()
    else:
        path.unlink()
    modified = next(mismatch.glob(f"*{suffix}"))
    modified.replace(clean / modified.name)

    with pytest.raises(AssertionError, match=re.escape(name)):
        check_distribution._inventory(clean, version("llm-recipes"))


@pytest.mark.parametrize("suffix", [".whl", ".tar.gz"])
def test_inventory_rejects_leaked_cache_in_prebuilt_archive(
    checkout: Path, tmp_path: Path, suffix: str
) -> None:
    kit = tmp_path / "kit"
    _build(checkout, kit, "--wheel", "--sdist")
    cache = PACKAGE / CACHE_FILES[0]
    marker = b"synthetic cache data"
    (checkout / cache).parent.mkdir(parents=True)
    (checkout / cache).write_bytes(marker)
    archive = next(kit.glob(f"*{suffix}"))
    if suffix == ".whl":
        with zipfile.ZipFile(archive, "a") as wheel:
            wheel.writestr(cache.relative_to("src").as_posix(), marker)
    else:
        staged = tmp_path / "staged"
        with tarfile.open(archive) as source:
            source.extractall(staged, filter="data")
        (root,) = staged.iterdir()
        (root / cache).parent.mkdir(parents=True)
        (root / cache).write_bytes(marker)
        with tarfile.open(archive, "w:gz") as source:
            source.add(root, arcname=root.name)

    with pytest.raises(AssertionError, match=re.escape(CACHE_FILES[0])):
        check_distribution._inventory(kit, version("llm-recipes"))
