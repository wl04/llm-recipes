import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState
from llm_recipes.domain.contracts import Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots

CHILD = """
import os, sys, time
from pathlib import Path
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.application.jobs import Worker

root = Path(sys.argv[1])
jobs = Jobs(Store(Roots.resolve(), root/'authority'))
def perform(step, intent):
    assert os.getsid(0) == os.getpid()
    assert not sys.stdin.read(1)
    assert 'FIXTURE_CREDENTIAL' not in os.environ
    deadline = time.monotonic() + 8
    while not (root/'parent-exited').exists():
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(0.01)
    return (('intent', intent),)

Worker(jobs, lambda plan: plan, perform).run(sys.argv[2], int(sys.argv[3]))
"""

PARENT = """
import sys
from llm_recipes.infrastructure.detached import Detached
from llm_recipes.infrastructure.paths import Roots

command = (sys.executable, '-I', '-c', sys.argv[1], sys.argv[2])
Detached(command, Roots.resolve())(sys.argv[3], 1)
"""


def test_spawn_detaches_without_credentials_or_terminal_and_finishes_after_parent_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(Roots.resolve(tmp_path / "custom-data"), tmp_path / "authority")
    jobs = Jobs(store)
    review = Review(store.initialize(), "test", "local", (Step("publish", "one"),))
    job_id = jobs.admit(review, "one").job_id
    monkeypatch.setenv("FIXTURE_CREDENTIAL", "fake")
    monkeypatch.setenv("LLM_RECIPES_DATA", str(store.roots.data))

    subprocess.run(
        [sys.executable, "-I", "-c", PARENT, CHILD, tmp_path, job_id],
        cwd=tmp_path,
        check=True,
        timeout=5,
        env=os.environ.copy(),
    )
    (tmp_path / "parent-exited").touch()

    deadline = time.monotonic() + 10
    while (job := jobs.inspect_job(job_id)).state in (JobState.QUEUED, JobState.RUNNING):
        if time.monotonic() >= deadline:
            pytest.fail(f"No detached completion: {job.state}")
        time.sleep(0.02)
    assert job.state == JobState.SUCCEEDED
    assert dict(job.progress[0].outputs)["intent"]
