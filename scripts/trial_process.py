"""Keep operation guards held by trial subprocesses that may outlive their frontend."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from lifecycle_locks import run_with_guard

_guard_descriptors: ContextVar[tuple[int, ...]] = ContextVar("trial_guard_descriptors", default=())


@contextmanager
def retain_trial_guards(*descriptors: int) -> Iterator[None]:
    token = _guard_descriptors.set((*_guard_descriptors.get(), *descriptors))
    try:
        yield
    finally:
        _guard_descriptors.reset(token)


def run_trial_process(
    command: list[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None
) -> None:
    if not (guards := _guard_descriptors.get()):
        subprocess.run(command, cwd=cwd, env=env, check=True)
        return
    status = run_with_guard(command, pass_fds=guards, cwd=cwd, env=env)
    if status:
        raise subprocess.CalledProcessError(status, command)
