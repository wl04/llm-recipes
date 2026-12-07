"""Probe the visible devices without initializing HIP in the serving process."""

import json
import subprocess
import sys
from pathlib import Path


def selected_device() -> tuple[int, str]:
    """Return the logical index and name of the single device matching the build lock."""
    probe = Path(__file__).resolve().parents[1] / "container/check_image.py"
    command = [sys.executable, str(probe), "--device-info"]
    info = json.loads(subprocess.check_output(command, text=True))
    return info["index"], info["gpu"]
