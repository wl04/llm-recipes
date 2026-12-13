"""Check the built binaries, Python API imports, and a HIP kernel on the workstation."""

import json
import subprocess
from pathlib import Path

import serve.server  # noqa: F401  # pyright: ignore[reportMissingImports]

lock = json.loads(Path("/opt/build/versions.lock.json").read_text())
print(json.dumps(lock, indent=2), flush=True)
for binary in ("strata", "strata-vision"):
    subprocess.run([f"/opt/strata/bin/{binary}", "--version"], check=True)
subprocess.run(["/opt/strata/bin/check_hip"], check=True)
print("Strata binaries, API imports, and HIP kernel: PASS")
