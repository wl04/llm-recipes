"""Exercise only the built wheel, with no source directory on the import path."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE_NAMES = frozenset({".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"})


def _require_assertions() -> None:
    if not __debug__:
        raise SystemExit("Distribution gate requires assertions")


def _is_development_cache(name: str) -> bool:
    return name in CACHE_NAMES or name.endswith((".pyc", ".pyo"))


def _package_files(source: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for directory, subdirs, names in (source / "llm_recipes").walk():
        subdirs[:] = [name for name in subdirs if not _is_development_cache(name)]
        for name in names:
            if _is_development_cache(name):
                continue
            path = directory / name
            if path.is_file():
                files[path.relative_to(source).as_posix()] = path
    return files


def _inventory(kit: Path, expected_version: str) -> Path:
    prefix = f"llm_recipes-{expected_version}"
    wheel = kit / f"{prefix}-py3-none-any.whl"
    source = kit / f"{prefix}.tar.gz"
    expected = _package_files(ROOT / "src")
    info = f"{prefix}.dist-info"
    metadata = {f"{info}/{name}" for name in ("METADATA", "WHEEL", "entry_points.txt", "RECORD")}
    payload = {**expected, f"{info}/licenses/LICENSE": ROOT / "LICENSE"}
    with zipfile.ZipFile(wheel) as archive:
        packaged = {name for name in archive.namelist() if not name.endswith("/")}
        expected_files = payload.keys() | metadata
        assert packaged == expected_files, packaged ^ expected_files
        for name, path in payload.items():
            assert archive.read(name) == path.read_bytes(), name
    sources = {f"src/{name}": path for name, path in expected.items()}
    sources.update({name: ROOT / name for name in ("README.md", "LICENSE", "pyproject.toml")})
    with tarfile.open(source) as contents:
        files = {
            member.name.split("/", 1)[1] for member in contents.getmembers() if not member.isdir()
        }
        expected_files = sources.keys() | {"PKG-INFO"}
        assert files == expected_files, files ^ expected_files
        for name, path in sources.items():
            stream = contents.extractfile(f"{prefix}/{name}")
            assert stream is not None, name
            with stream:
                raw = stream.read()
            assert raw == path.read_bytes(), name
            if name == "pyproject.toml":
                project = tomllib.loads(raw.decode())["project"]
                assert project["version"] == expected_version, "Unexpected sdist pyproject version"
    return wheel


def _locked_inputs(kit: Path) -> None:
    from scripts import build_release

    requirements = build_release._requirements()
    assert (kit / "requirements-runtime.txt").read_bytes() == requirements, "Stale requirements"
    for wheel in build_release._wheels(requirements):
        raw = (kit / wheel.filename).read_bytes()
        assert len(raw) == wheel.size, wheel.filename
        assert hashlib.sha256(raw).hexdigest() == wheel.digest, wheel.filename


def smoke(work: Path) -> str:
    """Build and check work/kit, then return its builder-supplied manifest SHA-256."""
    _require_assertions()
    subprocess.run(["uv", "build", "--out-dir", work], cwd=ROOT, check=True)
    assert len(list(work.glob("*.whl"))) == 1
    assert len(list(work.glob("*.tar.gz"))) == 1
    kit = work / "kit"
    house = os.getenv("LLM_RECIPES_WHEELHOUSE")
    builder = ROOT / "scripts/build_release.py"
    trusted = subprocess.run(
        [
            sys.executable,
            builder,
            "--dist",
            work,
            "--output",
            kit,
            *(["--wheelhouse", house] if house else ["--fetch"]),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=360,
    ).stdout.strip()
    checks = work / "checks"
    checks.mkdir(mode=0o700)
    check_prebuilt(checks, kit, trusted, version("llm-recipes"))
    return trusted


def check_prebuilt(work: Path, kit: Path, trusted: str, expected_version: str) -> None:
    """Check a private, immutable kit offline in an empty directory outside the checkout."""
    _require_assertions()
    work = work.resolve(strict=True)
    assert not work.is_relative_to(ROOT), "Check directory must be outside the checkout"
    assert not any(work.iterdir()), "Check directory must be empty"

    from llm_recipes.adapters import radiance, strata, tabbyapi
    from llm_recipes.infrastructure.releases import distribution

    candidate = distribution.inspect(kit, trusted)
    assert candidate.version == expected_version, "Unexpected release version"
    wheel = _inventory(kit, expected_version)
    _locked_inputs(kit)
    env = work / "isolated"
    python = env / "bin/python"
    cli = env / "bin/llm-recipes"
    offline = ["--offline", "--no-config", "--no-cache", "--no-python-downloads"]
    subprocess.run(["uv", "venv", *offline, "--python", "3.14", env], cwd=work, check=True)
    install = [
        "uv",
        "pip",
        "install",
        *offline,
        "--python",
        str(python),
        "--no-index",
        "--find-links",
        str(kit),
    ]
    subprocess.run(
        [
            *install,
            "--require-hashes",
            "--only-binary=:all:",
            "-r",
            kit / "requirements-runtime.txt",
        ],
        cwd=work,
        check=True,
    )
    subprocess.run([*install, "--no-deps", wheel], cwd=work, check=True)
    home = work / "empty"
    home.mkdir(mode=0o700)
    clean = {"PATH": "", "HOME": str(home), "LANG": "C.UTF-8"}

    def run(*args: str | Path) -> str:
        result = subprocess.run(
            args, cwd=home, env=clean, text=True, capture_output=True, timeout=25, check=False
        )
        assert result.returncode == 0, result.stderr or result.stdout
        return result.stdout

    for args in (("--version",), ("--help",), ("--offline", "--json", "paths")):
        assert run(cli, *args) == run(python, "-I", "-m", "llm_recipes", *args)
    assert run(cli, "--version").strip() == "llm-recipes " + expected_version
    try:
        paths = json.loads(run(cli, "--json", "paths"))
    except json.JSONDecodeError as exc:
        raise AssertionError("Installed paths command returned invalid JSON") from exc
    assert paths["result"]["data"].startswith(str(home))
    resource = run(
        python,
        "-I",
        "-c",
        "from importlib.resources import files; import llm_recipes as app; "
        "import sys; assert app.__file__.startswith(sys.prefix + '/'); "
        "from importlib.metadata import version; assert version('llm-recipes') == sys.argv[1]; "
        "print(files(app).joinpath('resources/interface.json').read_text())",
        expected_version,
    )
    try:
        interface = json.loads(resource)["bundle_interface"]
    except json.JSONDecodeError as exc:
        raise AssertionError("Invalid packaged interface") from exc
    assert type(interface) is int
    assert interface == 1
    assert not list(home.iterdir())
    isolated = (
        "import sys; from pathlib import Path; from llm_recipes.cli import main; "
        "raise SystemExit(main(sys.argv[1:], authority=Path.home()/'test-authority'))"
    )
    run(
        python,
        "-I",
        "-c",
        """
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from llm_recipes.cli import main
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.storage import StorageApp

async def choose(app):
    async with app.run_test(size=(80, 24)) as pilot:
        app.field.value = str(selected)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.press('ctrl+s')
        await app.workers.wait_for_complete()

with TemporaryDirectory(dir=Path.home()) as account:
    os.environ['HOME'] = account
    selected = Path(account) / 'models'
    authority = Path(account) / 'authority'
    with patch.object(StorageApp, 'run', lambda app: asyncio.run(choose(app))), \\
         patch.object(LauncherApp, 'run') as opened:
        assert main(['--offline', 'tui'], authority=authority) == 0
        opened.assert_called_once()
    assert Roots.resolve().data == selected
    assert main(['init', '--data', str(selected)], authority=authority) == 0
    assert main(['jobs', 'list'], authority=authority) == 0
""",
    )
    first = run(python, "-I", "-c", isolated, "init", "--json")
    second = run(python, "-I", "-c", isolated, "init", "--json")
    assert first == second
    assert '"store":' in first
    assert '"jobs":[]' in run(python, "-I", "-c", isolated, "jobs", "list", "--json")
    commands = work / "commands"
    commands.mkdir(mode=0o700)
    shim = commands / "llm-recipes"
    uv = shutil.which("uv")
    assert uv
    selected = run(
        python,
        "-I",
        "-B",
        "-c",
        isolated,
        "launcher",
        "install",
        kit,
        "--bin",
        commands,
        "--digest",
        trusted,
        "--uv",
        Path(uv).resolve(strict=True),
        "--json",
    )
    assert trusted in selected
    assert run(shim, "--version") == run(cli, "--version")
    assert run(shim, "--help") == run(cli, "--help")
    assert run(shim, "init", "--json") == first
    assert run(shim, "init", "--data", paths["result"]["data"], "--json") == first
    assert (home / ".config/llm-recipes/settings.toml").is_file()
    assert '"jobs":[]' in run(shim, "jobs", "list", "--json")
    assert trusted in run(shim, "launcher", "status", "--json")
    assert trusted in run(shim, "launcher", "uninstall", "--current", trusted, "--json")
    assert not shim.exists()
    assert run(python, "-I", "-c", isolated, "init", "--json") == first
    print("Offline release activation, stable entry, shared authority and uninstall passed.")
    fixtures = work / "harness"
    for source in (
        "scripts/installed_workflow.py",
        "scripts/installed_cases.py",
        "tests/instances/external.py",
        "tests/adapters/strata/fixture.py",
        "tests/adapters/tabbyapi/fixture.py",
        "tests/adapters/radiance/fixture.py",
        "tests/benchmarks/fixture.py",
    ):
        target = fixtures / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / source, target)
    driver = fixtures / "scripts/installed_workflow.py"
    run(python, "-I", driver, "inventory", ROOT)
    run(
        python,
        "-I",
        "-c",
        """
import asyncio
from pathlib import Path
from llm_recipes.bootstrap import launcher
from llm_recipes.tui.app import LauncherApp

async def check():
    ui = LauncherApp(launcher(None, True, authority=Path.home() / 'test-authority'))
    async with ui.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await ui.workers.wait_for_complete()
        assert ui.tabs.active == 'profiles'
        assert 'No profiles' in ui.export_screenshot().replace('&#160;', ' ')

asyncio.run(check())
""",
    )
    for family, stage in (
        ("strata", strata.stage),
        ("radiance", radiance.stage),
        ("tabbyapi", tabbyapi.stage),
    ):
        if family != "strata":
            home = work / family
            home.mkdir(mode=0o700)
            clean["HOME"] = str(home)
            run(python, "-I", "-c", isolated, "init", "--json")
        staged = home / "release"
        staged.mkdir(mode=0o700)
        release = stage(ROOT / "src/llm_recipes/runtime_contexts" / family, staged)
        run(python, "-I", driver, "queue", ROOT, family, release.sha256)
        subprocess.run([*install, "--no-deps", "--reinstall", wheel], cwd=work, check=True)
        run(python, "-I", driver, "resume", ROOT, family)
        print(f"Installed {family} CPU workflow, reinstallation, recovery and benchmark passed.")
    home = work / "shared"
    home.mkdir(mode=0o700)
    clean["HOME"] = str(home)
    run(python, "-I", "-c", isolated, "init", "--json")
    staged = home / "release"
    staged.mkdir(mode=0o700)
    release = strata.stage(ROOT / "src/llm_recipes/runtime_contexts/strata", staged)
    run(python, "-I", driver, "shared", ROOT, release.sha256)
    print("Model-free build, shared image, protected cleanup and receipt recovery passed.")
    for family in ("radiance", "strata", "tabbyapi"):
        home = work / f"starter-{family}"
        home.mkdir(mode=0o700)
        clean["HOME"] = str(home)
        run(python, "-I", "-c", isolated, "init", "--json")
        run(python, "-I", driver, "starter", ROOT, family)
        print(f"Installed {family} starter: exact approval, integrity and offline reuse passed.")
    print("Isolated wheel and sdist inventories, resources and command parity passed.")


if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(ROOT))
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/var/tmp")) as directory:
        smoke(Path(directory))
