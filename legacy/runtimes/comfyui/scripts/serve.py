"""Start the locked ComfyUI server on the workstation's discrete GPU."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main(argv: list[str] | None = None, *, log: Path = Path("/logs/server.log")) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-lock", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--models", type=Path, required=True)
    args = parser.parse_args(argv)
    sys.path.append("/repo-scripts")
    from container_process import run_logged

    try:
        if args.runtime_lock.read_bytes() != Path("/opt/build/versions.lock.json").read_bytes():
            raise ValueError("Image lock differs from the selected runtime; rebuild the image")
        probe = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "container/check_image.py"),
                "--device-info",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        gpu = json.loads(probe.stdout)
        identity = f"ComfyUI selected GPU: {json.dumps(gpu)}"
        with log.open("a", encoding="utf-8") as output:
            if probe.stderr:
                output.write(probe.stderr)
            print(identity, file=output)
        print(identity, flush=True)
        return run_logged(
            [
                sys.executable,
                "/opt/src/ComfyUI/main.py",
                "--listen",
                "0.0.0.0",
                "--port",
                str(args.port),
                "--models-directory",
                str(args.models),
                "--input-directory",
                "/comfy-data/input",
                "--output-directory",
                "/comfy-data/output",
                "--user-directory",
                "/comfy-data/user",
                "--temp-directory",
                "/tmp/comfyui",
                "--disable-all-custom-nodes",
                "--offline",
            ],
            log,
            dict(os.environ, HIP_VISIBLE_DEVICES=str(gpu["index"])),
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        message = f"ComfyUI startup failed: {error}"
        if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            detail = error.stderr
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            if detail:
                message += "\n" + detail.rstrip()
        print(message, file=sys.stderr)
        try:
            with log.open("a", encoding="utf-8") as output:
                print(message, file=output)
        except OSError as log_error:
            print(f"Cannot write {log}: {log_error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
