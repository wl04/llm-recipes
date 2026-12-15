"""Verify the runtime helper closure with Python 3.12 and no installed packages."""

import hashlib
import runpy
import sys
from pathlib import Path
from unittest.mock import patch


def check(work: Path) -> None:
    if not __debug__ or not sys.flags.isolated or sys.version_info[:2] != (3, 12):
        raise SystemExit("Run with isolated Python 3.12 and assertions enabled")
    source = Path(__file__).resolve().parents[1] / "runtimes/strata"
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
