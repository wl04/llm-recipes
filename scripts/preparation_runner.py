"""Foreground preparation execution with durable intent and plain per-stage logs."""

import codecs
import ctypes
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from preparation_jobs import PreparationJournal, identify_process

CHUNK_SIZE = 8192
PR_SET_CHILD_SUBREAPER = 36


class StageFailed(RuntimeError):
    def __init__(self, stage: str, returncode: int) -> None:
        self.returncode = returncode
        super().__init__(f"Preparation stage {stage} exited with status {returncode}")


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


def _wait_for_descendants() -> None:
    while True:
        try:
            os.waitpid(-1, 0)
        except ChildProcessError:
            return


def _run_child(log: BinaryIO, command: list[str]) -> int:
    _subreaper()
    plain = _PlainLog()
    try:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as child:
            if child.stdout is None:
                raise RuntimeError("Preparation worker requires a diagnostic pipe")
            while chunk := os.read(child.stdout.fileno(), CHUNK_SIZE):
                log.write(plain.feed(chunk))
                log.flush()
            log.write(plain.feed(b"", final=True))
            return child.wait()
    finally:
        _wait_for_descendants()


def _waiter(log_fd: int, command: list[str]) -> int:
    # EOF is deliberately not permission to run: the frontend may have crashed before journaling.
    with os.fdopen(log_fd, "wb") as log:
        if sys.stdin.buffer.read(1) != b"1":
            return 1
        try:
            returncode = _run_child(log, command)
        except OSError as error:
            plain = _PlainLog()
            log.write(plain.feed(f"Preparation worker: {error}\n".encode(), final=True))
            log.flush()
            os.fsync(log.fileno())
            return 1
        log.flush()
        os.fsync(log.fileno())
    print(returncode, flush=True)
    return 0


def _stream_log(worker: subprocess.Popen[bytes], log: int, progress: Callable[[str], None]) -> None:
    offset = 0
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        chunk = os.pread(log, CHUNK_SIZE, offset)
        if chunk:
            offset += len(chunk)
            if text := decoder.decode(chunk):
                progress(text)
            continue
        try:
            worker.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
        chunk = os.pread(log, CHUNK_SIZE, offset)
        if not chunk:
            break
        offset += len(chunk)
        if text := decoder.decode(chunk):
            progress(text)
    if text := decoder.decode(b"", final=True):
        progress(text)


def _execute(
    job: PreparationJournal,
    name: str,
    command: tuple[str, ...],
    guards: tuple[int, ...],
    progress: Callable[[str], None] | None,
) -> tuple[int, int]:
    log_path = job.log_path(name)
    descriptor = os.open(log_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        environment = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "PYTHONUNBUFFERED": "1"}
        worker = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), str(descriptor), *command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(*guards, descriptor),
            start_new_session=True,
            env=environment,
            bufsize=0,
        )
        assert worker.stdin is not None
        assert worker.stdout is not None
        try:
            with worker.stdin:
                identity = identify_process(worker.pid)
                if identity is None:
                    raise ValueError("Cannot identify the preparation worker")
                job.record_process(name, identity)
                worker.stdin.write(b"1")
            if progress is None:
                worker.wait()
            else:
                _stream_log(worker, descriptor, progress)
            evidence = worker.stdout.read(32)
            if worker.returncode != 0 or not evidence.strip():
                raise ValueError(f"Preparation worker did not report an exit; see {log_path}")
            return worker.pid, int(evidence)
        finally:
            worker.stdout.close()
            worker.poll()
    finally:
        os.close(descriptor)


def run_stage(
    job: PreparationJournal,
    name: str,
    command: tuple[str, ...],
    *,
    verify: Callable[[], None],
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
        group, returncode = _execute(job, name, command, guards, progress)
    except (Exception, KeyboardInterrupt) as error:
        job.fail_stage(name, str(error) or "Interrupted preparation")
        raise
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
        if returncode != 0:
            raise StageFailed(name, returncode) from error
        raise
    if returncode != 0:
        failure = StageFailed(name, returncode)
        job.fail_stage(name, str(failure), execution_stopped=True)
        raise failure
    job.verify_stage(name, verify)


if __name__ == "__main__":
    raise SystemExit(_waiter(int(sys.argv[1]), sys.argv[2:]))
