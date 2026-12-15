"""Run one trusted, non-forking benchmark CLI under a Linux directory lock."""

import fcntl
import math
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason

# Use an isolated interpreter rather than a preexec_fn in the threaded worker.
# The status pipe closes on exec, but the data directory lock must survive it.
_EXEC = """
import os, resource, sys
output, status = map(int, sys.argv[1:3])
os.set_inheritable(status, False)
os.fchdir(output)
os.close(output)
resource.setrlimit(resource.RLIMIT_FSIZE, (16 << 20, 16 << 20))
try:
    os.lstat('results.json')
except FileNotFoundError:
    os.write(status, b'+')
    try:
        os.execv(sys.argv[3], sys.argv[3:])
    finally:
        os.write(status, b'-')
"""


def _verify(path: Path, fd: int, reason: Reason) -> None:
    try:
        current = path.lstat()
        if (
            path.resolve(strict=True) != path
            or not os.path.samestat(current, os.fstat(fd))
            or current.st_uid != os.getuid()
            or stat.S_IMODE(current.st_mode) != 0o700
        ):
            raise Problem(reason, "Unsafe benchmark directory")
    except (OSError, ValueError) as exc:
        raise Problem(reason, "Cannot verify benchmark directory") from exc


@contextmanager
def _directory(path: Path, reason: Reason) -> Iterator[int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _verify(path, fd, reason)
            yield fd
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise Problem(reason, "Cannot establish benchmark preconditions") from exc


def _pass_fd(fd: int, stack: ExitStack) -> int:
    # DEVNULL redirection would overwrite a descriptor allocated in a vacant stdio slot.
    if fd > 2:
        return fd
    duplicate = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    stack.callback(os.close, duplicate)
    return duplicate


def _wait(child: subprocess.Popen[bytes], deadline: float, check: Callable[[], None]) -> int:
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Problem(Reason.FAILED, "Benchmark timed out")
            try:
                return child.wait(timeout=min(remaining, 0.1))
            except subprocess.TimeoutExpired:
                check()
    finally:
        if child.returncode is None:
            try:
                child.kill()
                child.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm benchmark exit") from exc


def _execute(
    argv: tuple[str, ...], lock: int, output: int, timeout: float, check: Callable[[], None]
) -> int:
    with ExitStack() as stack:
        reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        stack.callback(os.close, reader)
        stack.callback(os.close, writer)
        lock = _pass_fd(lock, stack)
        output = _pass_fd(output, stack)
        writer = _pass_fd(writer, stack)
        check()
        try:
            os.lstat("results.json", dir_fd=output)
        except FileNotFoundError:
            pass
        else:
            raise Problem(Reason.FAILED, "Benchmark output already exists")
        deadline = time.monotonic() + timeout
        child = subprocess.Popen(
            (sys.executable, "-I", "-S", "-c", _EXEC, str(output), str(writer), *argv),
            pass_fds=(lock, output, writer),
            env={"HOME": "/nonexistent", "PATH": "/nonexistent", "LC_ALL": "C"},
            cwd="/",
            umask=0o077,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        code = _wait(child, deadline, check)
        check()
        if os.read(reader, 2) != b"+":
            raise Problem(Reason.FAILED, "Cannot start benchmark command")
        return code


class Consumer:
    """Serialize benchmark work against the registered private data directory."""

    def __init__(self, data: Path, timeout: float = 21600) -> None:
        self._data = data
        self._timeout = timeout
        self._identity: os.stat_result | None = None

    @contextmanager
    def _locked(self) -> Iterator[int]:
        with _directory(self._data, Reason.UNCERTAIN) as fd:
            current = os.fstat(fd)
            if self._identity is None:
                self._identity = current
            elif not os.path.samestat(current, self._identity):
                raise Problem(Reason.UNCERTAIN, "Benchmark data directory replaced")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise Problem(Reason.UNCERTAIN, "Cannot exclude active benchmark") from exc
            try:
                _verify(self._data, fd, Reason.UNCERTAIN)
                yield fd
            finally:
                # Close only our copy; LOCK_UN would also unlock an orphan's copy.
                _verify(self._data, fd, Reason.UNCERTAIN)

    def require_idle(self) -> None:
        """Refuse recovery if a consumer could still be using the endpoint."""
        with self._locked():
            pass

    def run(
        self,
        argv: tuple[str, ...],
        root: Path,
        cancelled: Callable[[], bool],
        guard: Callable[[], None],
    ) -> int:
        """Execute the reviewed argv in a fresh report directory and return its exit status."""
        if (
            not isinstance(argv, tuple)
            or not argv
            or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            or not os.path.isabs(argv[0])
            or not math.isfinite(self._timeout)
            or self._timeout <= 0
            or root.parent != self._data / "reports"
            or not re.fullmatch("[0-9a-f]{32}", root.name)
        ):
            raise Problem(Reason.FAILED, "Invalid benchmark command, output or timeout")
        with (
            self._locked() as lock,
            _directory(root.parent, Reason.FAILED) as reports,
            _directory(root, Reason.FAILED) as output,
        ):

            def check() -> None:
                if cancelled():
                    raise Problem(Reason.FAILED, "Benchmark cancelled")
                guard()
                _verify(self._data, lock, Reason.UNCERTAIN)
                _verify(root.parent, reports, Reason.FAILED)
                _verify(root, output, Reason.FAILED)

            return _execute(argv, lock, output, self._timeout, check)
