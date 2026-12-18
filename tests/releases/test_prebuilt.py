"""Reject mismatched candidates before any installation or launcher execution."""

import io
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem
from scripts import build_release, check_distribution
from tests.releases import _distribution as fixture


def _sdist(kit: Path, checkout: Path) -> None:
    with tarfile.open(kit / fixture.SDIST, "w:gz") as archive:
        info = tarfile.TarInfo(f"{fixture.PROJECT}/PKG-INFO")
        raw = fixture.metadata("llm-recipes", fixture.VERSION).encode()
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        for name in ("src", "README.md", "LICENSE", "pyproject.toml"):
            archive.add(checkout / name, f"{fixture.PROJECT}/{name}")


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "work").mkdir(mode=0o700)
    kit = tmp_path / "kit"
    kit.mkdir(mode=0o700)
    fixture.wheels(kit)
    checkout = tmp_path / "checkout"
    package = checkout / "src/llm_recipes"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text(fixture.CLI)
    (package / "__main__.py").write_text("from .cli import main\nraise SystemExit(main())")
    (checkout / "README.md").write_text("Launcher")
    (checkout / "LICENSE").write_text("MIT")
    with zipfile.ZipFile(kit / fixture.WHEEL, "a") as wheel:
        wheel.writestr(f"{fixture.PROJECT}.dist-info/licenses/LICENSE", "MIT")
    (checkout / "pyproject.toml").write_text(f'[project]\nversion = "{fixture.VERSION}"\n')
    _sdist(kit, checkout)
    exported = (kit / fixture.REQUIREMENTS).read_bytes()
    (checkout / fixture.REQUIREMENTS).write_bytes(exported)
    runtime = (kit / fixture.RUNTIME).read_bytes()
    url = f"https://files.pythonhosted.org/packages/ab/cd/{'0' * 60}/{fixture.RUNTIME}"
    (checkout / "uv.lock").write_text(
        '[[package]]\nname = "sample-lib"\nversion = "1.0"\n'
        f'wheels = [{{url = "{url}", hash = "sha256:{fixture.sha(runtime)}", '
        f"size = {len(runtime)}}}]\n"
    )

    def offline(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[:2] != ["uv", "export"] or not {"--offline", "--locked"} <= set(command):
            pytest.fail("Unexpected subprocess before candidate acceptance")
        return subprocess.CompletedProcess(command, 0, exported)

    monkeypatch.setattr(check_distribution, "ROOT", checkout)
    monkeypatch.setattr(build_release, "ROOT", checkout)
    monkeypatch.setattr(subprocess, "run", offline)
    return kit


@pytest.mark.parametrize("change", ["digest", "extra", "tampered", "symlink"])
def test_check_prebuilt_rejects_unauthenticated_kit_before_installation(
    kit: Path, tmp_path: Path, change: str
) -> None:
    digest = fixture.manifest(kit)
    wheel = kit / fixture.WHEEL
    if change == "digest":
        digest = "0" * 64
    elif change == "extra":
        (kit / "unlisted").touch()
    elif change == "tampered":
        wheel.write_bytes(b"changed")
    else:
        wheel.symlink_to(wheel.rename(tmp_path / "target"))

    with pytest.raises(Problem):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, fixture.VERSION)


def test_check_prebuilt_rejects_wrong_expected_version_for_authenticated_kit(
    kit: Path, tmp_path: Path
) -> None:
    digest = fixture.manifest(kit)

    with pytest.raises(AssertionError, match="release version"):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, "0.2.0")


def test_check_prebuilt_rejects_wrong_pyproject_version_even_when_checkout_matches(
    kit: Path, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "pyproject.toml").write_text('[project]\nversion = "0.2.0"\n')
    _sdist(kit, checkout)
    digest = fixture.manifest(kit)

    with pytest.raises(AssertionError, match="pyproject version"):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, fixture.VERSION)


@pytest.mark.parametrize("archive", ["wheel", "sdist"])
def test_check_prebuilt_rejects_changed_source_with_matching_inventory(
    kit: Path, tmp_path: Path, archive: str
) -> None:
    checkout = tmp_path / "checkout"
    cli = checkout / "src/llm_recipes/cli.py"
    cli.write_text("raise SystemExit(1)")
    _sdist(kit, checkout)
    if archive == "sdist":
        cli.write_text(fixture.CLI)
    digest = fixture.manifest(kit)

    with pytest.raises(AssertionError, match=r"cli\.py"):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, fixture.VERSION)


def test_check_prebuilt_rejects_extra_payload_under_nested_dist_info(
    kit: Path, tmp_path: Path
) -> None:
    with zipfile.ZipFile(kit / fixture.WHEEL, "a") as wheel:
        wheel.writestr("llm_recipes/hidden.dist-info/extra.py", "")
    digest = fixture.manifest(kit)

    with pytest.raises(AssertionError, match=r"extra\.py"):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, fixture.VERSION)


def test_check_prebuilt_rejects_different_requirements_for_authenticated_kit(
    kit: Path, tmp_path: Path
) -> None:
    with (kit / fixture.REQUIREMENTS).open("a") as stream:
        stream.write("# different export\n")
    digest = fixture.manifest(kit)

    with pytest.raises(AssertionError, match="requirements"):
        check_distribution.check_prebuilt(tmp_path / "work", kit, digest, fixture.VERSION)


def test_check_prebuilt_rejects_runtime_hash_allowed_by_export_but_not_locked_for_wheel(
    kit: Path, tmp_path: Path
) -> None:
    lock = tmp_path / "checkout/uv.lock"
    digest = fixture.sha((kit / fixture.RUNTIME).read_bytes())
    lock.write_text(lock.read_text().replace(digest, "f" * 64))
    trusted = fixture.manifest(kit)

    with pytest.raises(AssertionError, match=re.escape(fixture.RUNTIME)):
        check_distribution.check_prebuilt(tmp_path / "work", kit, trusted, fixture.VERSION)


def test_check_prebuilt_refuses_disabled_assertions_when_imported(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-O",
            "-c",
            "import sys; sys.modules['llm_recipes'] = None; "
            "from scripts.check_distribution import check_prebuilt; "
            "from pathlib import Path; import sys; "
            "check_prebuilt(Path(sys.argv[1]), Path('/missing'), '', '')",
            tmp_path,
        ],
        cwd=check_distribution.ROOT,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "requires assertions" in result.stderr
