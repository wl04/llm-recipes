"""Bounded Linux CLI execution; never inherit client credentials or Docker settings."""

import contextlib
import fcntl
import math
import os
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from llm_recipes.domain.contracts import Problem, Reason


@dataclass(frozen=True, slots=True)
class Result:
    code: int
    out: str = field(default="", repr=False)
    err: str = field(default="", repr=False)


class Runner(Protocol):
    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result: ...


def require_foreground_terminal() -> None:
    """Refuse when the launcher does not own the controlling terminal's foreground."""
    detail = "Run in this session requires a foreground terminal"
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
        try:
            if os.tcgetpgrp(terminal) == os.getpgrp():
                return
        finally:
            os.close(terminal)
    except OSError as error:
        raise Problem(Reason.UNSUPPORTED, detail) from error
    raise Problem(Reason.UNSUPPORTED, detail)


def _stop(child: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(child.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=0.5)
        # A grandchild may still have the pipes open after the leader has exited.
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


@dataclass(frozen=True, slots=True)
class LocalRunner:
    cancelled: Callable[[], bool] = lambda: False
    timeout: float = 15
    max_bytes: int = 1 << 20

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        """Foreground is reserved for an explicit challenge on the caller's terminal."""
        return self._run(argv, foreground=foreground, pass_fds=())

    def _run(self, argv: tuple[str, ...], *, foreground: bool, pass_fds: tuple[int, ...]) -> Result:
        if (
            not argv
            or not argv[0].startswith("/")
            or any("\0" in arg for arg in argv)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
            or self.max_bytes <= 0
        ):
            raise Problem(Reason.INVALID, "Invalid command or process limits")
        if self.cancelled():
            raise Problem(Reason.BLOCKED, "Command cancelled before dispatch")
        try:
            child = subprocess.Popen(
                argv,
                pass_fds=pass_fds,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                cwd="/",
                stdin=None if foreground else subprocess.DEVNULL,
                stdout=None if foreground else subprocess.PIPE,
                stderr=None if foreground else subprocess.PIPE,
                # Keep the foreground user's session for tty-scoped noninteractive grants.
                process_group=None if foreground else 0,
            )
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "Executable not installed") from error
        except PermissionError as error:
            raise Problem(Reason.DENIED, "Execution denied") from error
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Cannot dispatch command") from error
        with child:
            try:
                return self._collect(child)
            except OSError as error:
                raise Problem(Reason.FAILED, "Process read failed") from error
            finally:
                if child.returncode is None:
                    if foreground:
                        child.kill()
                    else:
                        _stop(child)

    def _collect(self, child: subprocess.Popen[bytes]) -> Result:
        deadline = time.monotonic() + self.timeout
        out, err = bytearray(), bytearray()
        with selectors.DefaultSelector() as selector:
            for stream, buffer in ((child.stdout, out), (child.stderr, err)):
                if stream:
                    selector.register(stream, selectors.EVENT_READ, buffer)
            while True:
                if self.cancelled():
                    raise Problem(Reason.FAILED, "Child process cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Problem(Reason.UNAVAILABLE, "Command timed out")
                wait = min(remaining, 0.05)
                if not selector.get_map():
                    try:
                        code = child.wait(timeout=wait)
                    except subprocess.TimeoutExpired:
                        continue
                    return Result(code, out.decode(errors="replace"), err.decode(errors="replace"))
                for key, _ in selector.select(wait):
                    block = os.read(key.fd, 65536)
                    if not block:
                        selector.unregister(key.fd)
                    elif len(out) + len(err) + len(block) > self.max_bytes:
                        raise Problem(Reason.FAILED, "Process output limit exceeded")
                    else:
                        key.data.extend(block)


def _close_state(fd: int) -> None:
    # LOCK_UN would also release the lock held by a surviving child.
    try:
        os.close(fd)
    except OSError as error:
        raise Problem(Reason.UNCERTAIN, "Cannot close installation state directory") from error


def _private_state(state: Path, info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
        and state.resolve(strict=True) == state
        and os.path.samestat(info, state.lstat())
    )


def require_installation_state(state: Path) -> None:
    try:
        if _private_state(state, state.lstat()):
            return
    except (OSError, ValueError) as error:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect installation state directory") from error
    raise Problem(
        Reason.BLOCKED,
        "Installation requires a private state directory",
        remedy="Check the registered state path, owner and 0700 permissions, then review again",
    )


def _lock_state(state: Path, stack: contextlib.ExitStack) -> int:
    try:
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(_close_state, fd)
        if fd <= 2:
            # Popen redirects all three standard streams, including vacant slots.
            fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
            stack.callback(_close_state, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not _private_state(state, os.fstat(fd)):
            raise Problem(Reason.UNCERTAIN, "Unsafe installation state directory")
    except (OSError, ValueError) as error:
        raise Problem(Reason.UNCERTAIN, "Cannot exclude an active installer") from error
    return fd


@contextlib.contextmanager
def installation_runner(state: Path, runner: Runner) -> Iterator[Runner]:
    """Exclude recovery while trusted local installer commands retain the state lock."""
    with contextlib.ExitStack() as stack:
        fd: int | None = _lock_state(state, stack)

        def bound(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if fd is None:
                raise Problem(Reason.UNCERTAIN, "Installation scope has ended")
            if foreground:
                raise Problem(Reason.INVALID, "Installation cannot use foreground authentication")
            if isinstance(runner, LocalRunner):
                return runner._run(argv, foreground=False, pass_fds=(fd,))
            return runner(argv)

        try:
            yield bound
        finally:
            fd = None
