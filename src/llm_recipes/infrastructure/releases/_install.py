"""Install only explicit wheel paths. No resolution, build, activation or ambient settings."""

import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from llm_recipes.domain.contracts import Problem, Reason

from . import _shim

_OFFLINE = ("--offline", "--no-config", "--no-cache", "--no-python-downloads")
_OUTPUT_LIMIT = 128 << 10


def _run(work: Path, command: str, *args: str) -> bytes:
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "HOME": str(work),
        "TMPDIR": str(work),
        "XDG_RUNTIME_DIR": str(work),
        **{f"XDG_{kind}_HOME": str(work / kind) for kind in ("CONFIG", "CACHE", "DATA", "STATE")},
    }
    with TemporaryFile(dir=work) as output:
        try:
            result = subprocess.run(
                [command, *args],
                check=False,
                env=env,
                cwd=work,
                umask=0o077,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise Problem(Reason.UNAVAILABLE, "Release staging timed out") from exc
        if result.returncode or output.tell() > _OUTPUT_LIMIT:
            raise Problem(Reason.FAILED, "Release installation or smoke check failed")
        output.seek(0)
        return output.read(_OUTPUT_LIMIT + 1)


def _smoke(work: Path, env: Path, version: str) -> None:
    python = str(env / "bin/python")
    entry = str(env / "bin/llm-recipes")
    for flag in ("--version", "--help"):
        package = _run(work, python, "-I", "-B", "-m", "llm_recipes", flag)
        script = _run(work, python, "-I", "-B", entry, flag)
        stable = _run(work, *_shim.invocation(python, work / "test-authority", flag))
        if (
            not package.strip()
            or package != script
            or package != stable
            or (flag == "--version" and package.strip() != f"llm-recipes {version}".encode())
        ):
            raise Problem(Reason.INVALID, "Installed launcher identity or entry point mismatch")


def install(destination: Path, uv: Path, versions: dict[str, str]) -> None:
    env = destination / "env"
    python = str(env / "bin/python")
    wheels = [
        str(destination / "release" / f"{name}-{version}-py3-none-any.whl")
        for name, version in versions.items()
    ]
    with TemporaryDirectory(dir=destination) as directory:
        work = Path(directory)
        if _run(work, str(uv), "--version").split()[:2] != [b"uv", b"0.11.20"]:
            raise Problem(Reason.UNSUPPORTED, "Release staging requires uv 0.11.20")
        _run(work, sys.executable, "-I", "-B", "-m", "venv", "--copies", "--without-pip", str(env))
        # The launcher uses absolute paths; shell activation scripts are not needed.
        # venv copies their template permissions regardless of the subprocess umask.
        for name in ("activate", "activate.csh", "activate.fish", "Activate.ps1"):
            (env / "bin" / name).unlink(missing_ok=True)
        _run(
            work,
            str(uv),
            "pip",
            "install",
            "--python",
            python,
            *_OFFLINE,
            "--no-index",
            "--no-deps",
            "--only-binary=:all:",
            "--link-mode=copy",
            *wheels,
        )
        _run(work, str(uv), "pip", "check", "--python", python, *_OFFLINE)
        # uv creates its environment lock with shared permissions even under umask 077.
        (env / ".lock").chmod(0o600, follow_symlinks=False)
        packages = env / "lib/python3.14/site-packages"
        installed = sorted(
            (dist.name.lower().replace("-", "_"), dist.version)
            for dist in distributions(path=[str(packages)])
        )
        if installed != sorted(versions.items()):
            raise Problem(Reason.INVALID, "Installed distribution set differs from release")
        _smoke(work, env, versions["llm_recipes"])
