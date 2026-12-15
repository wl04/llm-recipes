"""Exercise only the built wheel, with no source directory on the import path."""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from importlib.metadata import version
from pathlib import Path

from llm_recipes.adapters import radiance, strata, tabbyapi

ROOT = Path(__file__).resolve().parents[1]


def inventory(directory: Path) -> Path:
    (wheel,) = directory.glob("*.whl")
    (source,) = directory.glob("*.tar.gz")
    expected = {
        path.relative_to(ROOT / "src").as_posix()
        for path in (ROOT / "src/llm_recipes").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }
    with zipfile.ZipFile(wheel) as archive:
        packaged = {
            name
            for name in archive.namelist()
            if ".dist-info/" not in name and not name.endswith("/")
        }
        assert packaged == expected, packaged ^ expected
    with tarfile.open(source) as contents:
        files = {
            member.name.split("/", 1)[1] for member in contents.getmembers() if not member.isdir()
        }
        assert files == {"README.md", "PKG-INFO", "LICENSE", "pyproject.toml"} | {
            f"src/{name}" for name in expected
        }, files
    return wheel


def smoke(work: Path) -> None:
    subprocess.run(["uv", "build", "--out-dir", work], cwd=ROOT, check=True)
    wheel = inventory(work)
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
    env = work / "isolated"
    python = env / "bin/python"
    cli = env / "bin/llm-recipes"
    subprocess.run(["uv", "venv", "--python", "3.14", env], cwd=work, check=True)
    install = [
        "uv",
        "pip",
        "install",
        "--python",
        str(python),
        "--no-index",
        "--find-links",
        str(kit),
    ]
    subprocess.run(
        [
            *install,
            "--offline",
            "--require-hashes",
            "--only-binary=:all:",
            "-r",
            ROOT / "requirements-runtime.txt",
        ],
        cwd=work,
        check=True,
    )
    subprocess.run([*install, "--offline", "--no-deps", wheel], cwd=work, check=True)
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
    assert run(cli, "--version").strip() == "llm-recipes " + version("llm-recipes")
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
        "print(files(app).joinpath('resources/interface.json').read_text())",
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
        release = stage(ROOT / "runtimes" / family, staged)
        run(python, "-I", driver, "queue", ROOT, family, release.sha256)
        subprocess.run(
            [*install, "--offline", "--no-deps", "--reinstall", wheel], cwd=work, check=True
        )
        run(python, "-I", driver, "resume", ROOT, family)
        print(f"Installed {family} CPU workflow, reinstallation, recovery and benchmark passed.")
    home = work / "shared"
    home.mkdir(mode=0o700)
    clean["HOME"] = str(home)
    run(python, "-I", "-c", isolated, "init", "--json")
    staged = home / "release"
    staged.mkdir(mode=0o700)
    release = strata.stage(ROOT / "runtimes/strata", staged)
    run(python, "-I", driver, "shared", ROOT, release.sha256)
    print("Model-free build, shared image, protected cleanup and receipt recovery passed.")
    print("Isolated wheel and sdist inventories, resources and command parity passed.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Distribution gate requires assertions")
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/var/tmp")) as directory:
        smoke(Path(directory))
