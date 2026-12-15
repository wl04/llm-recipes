"""Run a container service with Docker and persistent host logs."""

import signal
import subprocess
import sys
from pathlib import Path
from types import FrameType


def run_logged(command: list[str], log: Path, environment: dict[str, str]) -> int:
    """Relay combined output to Docker and a persistent log; forward stop signals."""
    with (
        log.open("a", encoding="utf-8") as output,
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=environment,
        ) as process,
    ):

        def forward(signum: int, frame: FrameType | None) -> None:
            if process.poll() is None:
                process.send_signal(signum)

        previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            if process.stdout is None:
                raise RuntimeError("Service output pipe is unavailable")
            for line in process.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                output.write(line)
                output.flush()
            return process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=110)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
