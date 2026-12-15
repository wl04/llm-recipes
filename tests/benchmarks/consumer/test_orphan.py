import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.consumer import Consumer

_CHILD = """
import time
from pathlib import Path
stop = Path('stop')
deadline = time.monotonic() + 10
Path('ready').touch()
while not stop.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path('done').touch()
"""
_OWNER = """
import os, sys
from pathlib import Path
from llm_recipes.infrastructure.consumer import Consumer
root = Path(sys.argv[1])
if sys.argv[2] == 'closed':
    os.closerange(0, 3)
def check():
    if (root / 'ready').exists():
        os._exit(23)
Consumer(root.parent.parent, 8).run(tuple(sys.argv[3:]), root, lambda: False, check)
"""


@pytest.mark.parametrize("stdio", ["open", "closed"])
def test_require_idle_refuses_probe_until_orphan_releases_lock(tmp_path: Path, stdio: str) -> None:
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    root = reports / ("a" * 32)
    root.mkdir(mode=0o700)
    consumer = Consumer(tmp_path)
    python = (sys.executable, "-I", "-S", "-c")
    owner = subprocess.Popen(
        (sys.executable, "-I", "-c", _OWNER, str(root), stdio, *python, _CHILD),
        cwd=tmp_path,
        env={"HOME": "/nonexistent"},
        stdin=subprocess.DEVNULL,
    )
    try:
        assert owner.wait(timeout=5) == 23
        assert (root / "ready").exists()

        with pytest.raises(Problem) as error:
            consumer.require_idle()
        assert error.value.reason == Reason.UNCERTAIN
        with pytest.raises(Problem) as conflict:
            Consumer(tmp_path).run((*python, "pass"), root, lambda: False, lambda: None)
        assert conflict.value.reason == Reason.UNCERTAIN
    finally:
        (root / "stop").touch()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=2)
        deadline = time.monotonic() + 5
        while True:
            try:
                consumer.require_idle()
            except Problem:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
            else:
                break
    assert (root / "done").exists()
