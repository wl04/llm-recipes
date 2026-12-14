"""Scope sudo policy and retain operation guards across trial subprocesses."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from lifecycle_locks import run_with_guard

_guard_descriptors: ContextVar[tuple[int, ...]] = ContextVar("trial_guard_descriptors", default=())
_sudo_noninteractive: ContextVar[bool] = ContextVar("trial_sudo_noninteractive", default=False)


class TrialPreflightRefusal(ValueError):
    """A smoke preflight refused before launch, with no previous isolate left running."""


class StoppedTrialFailure(ValueError):
    """Verification failed after a started isolate was confirmed stopped."""


@contextmanager
def trial_sudo_mode(*, noninteractive: bool) -> Iterator[None]:
    token = _sudo_noninteractive.set(noninteractive)
    try:
        yield
    finally:
        _sudo_noninteractive.reset(token)


def trial_sudo_interactive() -> bool:
    return not _sudo_noninteractive.get()


def trial_sudo_argv(command: list[str]) -> list[str]:
    if not trial_sudo_interactive() and command[:1] == ["sudo"] and command[1:2] != ["-n"]:
        return ["sudo", "-n", *command[1:]]
    return command


@contextmanager
def retain_trial_guards(*descriptors: int) -> Iterator[None]:
    token = _guard_descriptors.set((*_guard_descriptors.get(), *descriptors))
    try:
        yield
    finally:
        _guard_descriptors.reset(token)


def run_trial_process(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    child_fds: tuple[int, ...] = (),
) -> None:
    command = trial_sudo_argv(command)
    guards = _guard_descriptors.get()
    if not set(child_fds).issubset(guards):
        raise ValueError("Trial child descriptors must be retained guards")
    if not guards:
        subprocess.run(command, cwd=cwd, env=env, check=True)
        return
    status = run_with_guard(command, pass_fds=guards, child_fds=child_fds, cwd=cwd, env=env)
    if status:
        raise subprocess.CalledProcessError(status, command)
