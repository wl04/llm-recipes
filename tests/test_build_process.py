import fcntl
import os
import selectors
import subprocess
import sys
from pathlib import Path

import build_runtime
import pytest
from lifecycle_locks import file_guard


def test_run_guarded_build_retains_exclusion_when_child_closes_inherited_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "operation.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    parent_closed = False

    def simulate_parent_exit(
        command: list[str], *, check: bool, pass_fds: tuple[int, ...]
    ) -> subprocess.CompletedProcess[str]:
        nonlocal parent_closed
        child = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, pass_fds=pass_fds
        )
        try:
            assert child.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=5), "Child did not become ready"
            assert child.stdout.readline().strip() == "ready"
            os.close(descriptor)
            parent_closed = True
            with pytest.raises(ValueError, match="busy"), file_guard(lock, exclusive=True):
                pytest.fail("Guard disappeared after parent exit")
        finally:
            try:
                child.communicate("\n", timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=5)
                raise
        return subprocess.CompletedProcess(command, child.returncode, "", "")

    monkeypatch.setattr(subprocess, "run", simulate_parent_exit)
    command = [
        sys.executable,
        "-c",
        f"import os, sys; os.closerange(3, {descriptor + 256}); "
        "print('ready', flush=True); sys.stdin.readline()",
    ]

    try:
        assert build_runtime.run_guarded_build(command, pass_fds=(descriptor,)) == 0
    finally:
        if not parent_closed:
            os.close(descriptor)
