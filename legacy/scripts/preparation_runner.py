"""Foreground preparation execution with durable intent and plain per-stage logs."""

import codecs
import ctypes
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from preparation_jobs import (
    PreparationJournal,
    ProcessIdentity,
    cancellation_requested,
    identify_process,
    read_worker_result,
    record_worker_result,
    request_worker_cancel,
)

CHUNK_SIZE = 8192
CANCEL_TIMEOUT = 20.0
PR_SET_CHILD_SUBREAPER = 36


class StageFailed(RuntimeError):
    def __init__(self, stage: str, returncode: int) -> None:
        self.returncode = returncode
        super().__init__(f"Preparation stage {stage} exited with status {returncode}")


class StageCancelled(RuntimeError):
    """Cancellation was requested and owned execution was confirmed stopped."""


class _LaunchFailed(RuntimeError):
    """The command was never spawned."""


class _PreflightFailed(RuntimeError):
    """Waiter setup failed before attempting to start the command."""


class _PlainLog:
    def __init__(self) -> None:
        self._state = "text"
        self._decode = codecs.getincrementaldecoder("utf-8")("replace")

    def feed(self, chunk: bytes, *, final: bool = False) -> bytes:
        output = []
        for char in self._decode.decode(chunk, final):
            state = self._state
            if state == "text":
                if char == "\x1b":
                    self._state = "escape"
                elif char == "\r":
                    output.append("\n")
                elif char in "\t\n" or char.isprintable():
                    output.append(char)
            elif state == "escape":
                if char == "[":
                    self._state = "csi"
                elif char in "]PX^_":
                    self._state = "string"
                elif " " <= char <= "/":
                    self._state = "intermediate"
                else:
                    self._state = "text"
            elif state == "string":
                if char == "\x07":
                    self._state = "text"
                elif char == "\x1b":
                    self._state = "terminator"
            elif state == "terminator":
                self._state = "text" if char == "\\" else "string"
            elif "@" <= char <= "~" or (state == "intermediate" and "0" <= char <= "?"):
                self._state = "text"
        return "".join(output).encode("utf-8")


def _subreaper() -> None:
    # Keep guards until orphaned descendants have also stopped, including re-sessioned helpers.
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def _wait_for_descendants(maybe_cancel: Callable[[], None]) -> None:
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0] != 0:
                continue
        except ChildProcessError:
            return
        maybe_cancel()
        time.sleep(0.1)


def _run_child(
    log: BinaryIO,
    command: list[str],
    directory: Path,
    guards: tuple[int, ...],
) -> int | None:
    try:
        _subreaper()
        if cancellation_requested(directory):
            return None
    except (OSError, ValueError) as error:
        raise _PreflightFailed(str(error)) from error

    # Signal the worker group without interrupting the frontend or abandoning its children.
    signal.signal(signal.SIGTERM, lambda _number, _frame: None)
    sent = False
    cancel_error: OSError | ValueError | None = None

    def maybe_cancel() -> None:
        nonlocal sent, cancel_error
        if sent:
            return
        try:
            if cancellation_requested(directory):
                os.killpg(os.getpgrp(), signal.SIGTERM)
                sent = True
        except (OSError, ValueError) as error:
            cancel_error = error

    plain = _PlainLog()
    try:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            pass_fds=guards,
        )
    except OSError as error:
        raise _LaunchFailed(str(error)) from error
    try:
        with child:
            if child.stdout is None:
                raise RuntimeError("Preparation worker requires a diagnostic pipe")
            descriptor = child.stdout.fileno()
            while True:
                maybe_cancel()
                if not select.select([descriptor], [], [], 0.1)[0]:
                    continue
                chunk = os.read(descriptor, CHUNK_SIZE)
                if not chunk:
                    break
                log.write(plain.feed(chunk))
                log.flush()
            log.write(plain.feed(b"", final=True))
            while True:
                maybe_cancel()
                try:
                    returncode = child.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
    finally:
        _wait_for_descendants(maybe_cancel)
    if cancel_error is not None:
        log.write(plain.feed(f"Cancellation could not be requested: {cancel_error}\n".encode()))
    return returncode


def _waiter(
    log_fd: int,
    directory: Path,
    name: str,
    command: list[str],
    guards: tuple[int, ...],
) -> int:
    if os.getpid() != os.getpgrp():
        raise ValueError("Preparation waiter requires its own process group")
    # EOF is deliberately not permission to run: the frontend may have crashed before journaling.
    with os.fdopen(log_fd, "wb") as log:
        if sys.stdin.buffer.read(1) != b"1":
            os.fsync(log.fileno())
            record_worker_result(directory, name, "not-started")
            return 1
        try:
            returncode = _run_child(log, command, directory, guards)
        except (_LaunchFailed, _PreflightFailed, OSError, ValueError) as error:
            plain = _PlainLog()
            log.write(plain.feed(f"Preparation worker: {error}\n".encode(), final=True))
            log.flush()
            os.fsync(log.fileno())
            if isinstance(error, _LaunchFailed):
                record_worker_result(directory, name, "launch-failed")
            elif isinstance(error, _PreflightFailed):
                record_worker_result(directory, name, "not-started")
            return 1
        log.flush()
        os.fsync(log.fileno())
    record_worker_result(directory, name, "not-started" if returncode is None else str(returncode))
    return 0


def _observe(
    worker: subprocess.Popen[bytes],
    directory: Path,
    log: int,
    progress: Callable[[str], None] | None,
) -> None:
    offset = 0
    deadline = None
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        stopped = worker.poll() is not None
        if not stopped and cancellation_requested(directory):
            now = time.monotonic()
            if deadline is None:
                deadline = now + CANCEL_TIMEOUT
            elif now >= deadline:
                raise ValueError("Cancellation not confirmed; preparation requires recovery")
        if progress is not None and (chunk := os.pread(log, CHUNK_SIZE, offset)):
            offset += len(chunk)
            if text := decoder.decode(chunk):
                progress(text)
            continue
        if stopped:
            break
        try:
            worker.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
    if progress is not None and (text := decoder.decode(b"", final=True)):
        progress(text)


def run_waited_command(
    directory: Path,
    name: str,
    command: tuple[str, ...],
    record_process: Callable[[ProcessIdentity], None],
    guards: tuple[int, ...],
    progress: Callable[[str], None] | None,
) -> tuple[int, int | None]:
    """Gate owned execution on durable launch intent while retaining inherited leases."""
    log_path = directory / f"{name}.log"
    descriptor = os.open(log_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        environment = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "PYTHONUNBUFFERED": "1"}
        environment["LLM_RECIPES_GUARD_FDS"] = ",".join(str(guard) for guard in guards)
        worker = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                str(descriptor),
                str(directory),
                name,
                *command,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(*guards, descriptor),
            # Keep the terminal-scoped sudo ticket while isolating job cancellation.
            process_group=0,
            env=environment,
            bufsize=0,
        )
        assert worker.stdin is not None
        try:
            with worker.stdin:
                identity = identify_process(worker.pid)
                if identity is None:
                    raise ValueError("Cannot identify the preparation worker")
                record_process(identity)
                worker.stdin.write(b"1")
            _observe(worker, directory, descriptor, progress)
            if worker.returncode != 0:
                raise ValueError(f"Preparation worker did not report an exit; see {log_path}")
            evidence = read_worker_result(directory, name)
            from job_history import seal_log

            try:
                seal_log(directory, name, descriptor)
            except (OSError, ValueError) as error:
                print(f"Keep log without confirmed ownership: {error}", file=sys.stderr)
            return worker.pid, None if evidence == "not-started" else int(evidence)
        except KeyboardInterrupt:
            request_worker_cancel(directory)
            raise
        finally:
            worker.poll()
    finally:
        os.close(descriptor)


def run_stage(
    job: PreparationJournal,
    name: str,
    command: tuple[str, ...],
    *,
    verify: Callable[[], None] | None,
    confirm_stopped: Callable[[], None],
    guards: tuple[int, ...] = (),
    progress: Callable[[str], None] | None = None,
    container: str | None = None,
) -> None:
    """Run under caller-owned guards; confirm external termination separately from process exit."""
    if not command or not command[0]:
        raise ValueError("Preparation requires a command")
    job.begin_stage(name, container=container)
    try:
        job.log_path(name)
        group, returncode = run_waited_command(
            job.directory,
            name,
            command,
            lambda identity: job.record_process(name, identity),
            guards,
            progress,
        )
    except (Exception, KeyboardInterrupt) as error:
        job.fail_stage(name, str(error) or "Interrupted preparation")
        raise
    if returncode is not None:
        job.record_exit(name, returncode)
    try:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError("Preparation process group is still active")
        confirm_stopped()
    except (Exception, KeyboardInterrupt) as error:
        job.fail_stage(name, str(error) or "Termination not confirmed")
        if returncode is not None and returncode != 0:
            raise StageFailed(name, returncode) from error
        raise
    if cancellation_requested(job.directory):
        job.finish_interrupted(
            execution_stopped=True, cancelled=True, detail="Cancellation confirmed"
        )
        raise StageCancelled(f"Preparation stage {name} cancelled")
    if returncode is None:
        job.fail_stage(name, "No command execution evidence")
        raise ValueError("No command execution evidence")
    if returncode != 0:
        failure = StageFailed(name, returncode)
        job.fail_stage(name, str(failure), execution_stopped=True)
        raise failure
    if verify is not None:
        job.verify_stage(name, verify)


if __name__ == "__main__":
    descriptors = os.environ.pop("LLM_RECIPES_GUARD_FDS", "")
    inherited = tuple(int(part) for part in descriptors.split(",") if part)
    raise SystemExit(
        _waiter(int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4:], inherited)
    )
