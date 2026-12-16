"""Verify the runtime helper closure with Python 3.12 and no installed packages."""

import hashlib
import runpy
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


def check_install(source: Path, work: Path) -> None:
    recipe = (source / "Dockerfile").read_text().replace("\\\n", "")
    (setup,) = (line for line in recipe.splitlines() if line.startswith("RUN python3 -m venv "))
    create, _, install, verify, _ = (shlex.split(part) for part in setup[4:].split("&&"))
    assert create == ["python3", "-m", "venv", "/opt/venv"]
    prefix = work / "venv"
    subprocess.run(
        [sys.executable, "-I", "-m", "venv", "--without-pip", prefix], check=True, timeout=15
    )
    # Simulate a shell retaining its first lookup. Never invoke a real package manager.
    interpreters = {
        "python3": Path(sys.executable),
        "/opt/venv/bin/python3": prefix / "bin/python3",
    }
    mock = work / "mock_pip.py"
    mock.write_text(
        "import sys\nfrom pathlib import Path\n"
        "assert Path(sys.prefix) == Path(__file__).parent / 'venv'\n"
        "assert sys.version_info[:2] == (3, 12)\n"
        "assert sys.argv[1:] == ['check'] or sys.argv[1:3] == ['--isolated', 'install']\n"
    )
    for executable, module, tool, *args in (install, verify):
        assert (module, tool) == ("-m", "pip")
        subprocess.run([interpreters[executable], "-I", mock, *args], check=True, timeout=10)


def check(work: Path) -> None:
    if not __debug__ or not sys.flags.isolated or sys.version_info[:2] != (3, 12):
        raise SystemExit("Run with isolated Python 3.12 and assertions enabled")
    source = Path(__file__).resolve().parents[1] / "src/llm_recipes/runtime_contexts/strata"
    check_install(source, work.resolve(strict=True))
    fetch = runpy.run_path(str(source / "fetch_sources.py"))
    commands = runpy.run_path(str(source / "commands.py"))
    lock = source / "versions.lock.json"
    assert fetch["LOCK_SHA256"] == hashlib.sha256(lock.read_bytes()).hexdigest()

    model = work / "input"
    model.mkdir()
    (model / "tiny.gguf").write_bytes(b"GGUF")
    output = work / "pack-output"
    output.mkdir()
    with patch("subprocess.run") as executor:
        commands["convert"](model, output, ["pack", "bf16"])
        executor.assert_called_once_with(
            [
                sys.executable,
                "/opt/src/strata/tools/iq_pack.py",
                "--gguf",
                str(model / "tiny.gguf"),
                "--out",
                str(output / "pack"),
                "--compat-bf16",
            ],
            check=True,
        )
    config = commands["config"](model, ["8192", "text", "plain", "api"])
    assert config["model_name"] == "api"
    assert config["drafting"] == "off"
    assert "vision" not in config
    print(f"Python {sys.version.split()[0]}: isolated Strata helper checks passed.")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
