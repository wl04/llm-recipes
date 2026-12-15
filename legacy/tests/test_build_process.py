import os
import selectors
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from lifecycle_locks import file_guard


@pytest.mark.parametrize("kind", ["build", "trial", "comfyui"])
def test_guarded_command_retains_exclusion_when_frontend_is_interrupted(
    tmp_path: Path,
    kind: str,
) -> None:
    lock = tmp_path / (".comfyui-data.lock" if kind == "comfyui" else "operation.lock")
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    frontend = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from build_runtime import run_guarded_build
from launcher import comfyui_data_guard
from lifecycle_locks import file_guard
from trial_process import retain_trial_guards, run_trial_process
lock = Path(sys.argv[2])
kind = sys.argv[3]
if kind == 'comfyui':
    lock_context = comfyui_data_guard(lock.parent, exclusive=True)
else:
    lock_context = file_guard(lock, exclusive=True)
worker = [sys.executable, '-c', "import sys; print('ready', flush=True); sys.stdin.readline()"]
try:
    with lock_context as descriptor:
        if kind != 'build':
            with retain_trial_guards(descriptor):
                run_trial_process(worker, cwd=lock.parent)
        else:
            run_guarded_build(worker, pass_fds=(descriptor,))
except KeyboardInterrupt:
    raise SystemExit(130)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", frontend, str(scripts), str(lock), kind],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=5), "Worker did not become ready"
        assert process.stdout.readline().strip() == "ready"

        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=5) == 130

        with pytest.raises(ValueError, match="busy"), file_guard(lock, exclusive=True):
            pytest.fail("Guard disappeared while the child still held its input pipe")
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate("\n", timeout=5)

    with file_guard(lock, exclusive=True) as descriptor:
        assert os.fstat(descriptor).st_ino == lock.stat().st_ino
