"""Optional, bounded Linux telemetry independent of benchmark execution."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Thread

from llm_recipes.application.contracts import GPU
from llm_recipes.domain.contracts import canonical
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.telemetry.sampling import Sample, sample

_MAX_BYTES = 8 * 1024 * 1024
_WAIT_SECONDS = 1.0
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CREATE = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


@contextmanager
def _output(path: Path) -> Iterator[int]:
    if path.name != "telemetry.jsonl" or ".." in path.parts:
        raise ValueError
    directory = os.open(path.anchor or ".", _DIRECTORY)
    try:
        for part in path.parent.parts[1 if path.anchor else 0 :]:
            previous, directory = directory, os.open(part, _DIRECTORY, dir_fd=directory)
            os.close(previous)
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError
        fd = os.open(path.name, _CREATE, 0o600, dir_fd=directory)
        try:
            os.fchmod(fd, 0o600)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(directory)


@dataclass(slots=True)
class Recording:
    """Count of written samples and a safe warning, available after the scope exits."""

    samples: int = 0
    warning: str = ""


@dataclass(frozen=True, slots=True)
class Monitor:
    """Sample on entry, then at intervals until cancellation or the file budget is reached."""

    host: LinuxHost
    interval_s: float = 1.0
    max_bytes: int = _MAX_BYTES

    def sample(self, gpu: GPU) -> Sample:
        """Take a single host-wide reading and check the requested device identity."""
        return sample(self.host, gpu)

    def _run(self, path: Path, gpu: GPU, ready: Event, stop: Event, result: Recording) -> None:
        try:
            if not 0.01 <= self.interval_s <= 3600 or not 0 < self.max_bytes <= _MAX_BYTES:
                raise ValueError
            remaining = self.max_bytes
            with _output(path) as fd:
                while not stop.is_set():
                    reading = self.sample(gpu)
                    if stop.is_set():
                        break
                    if reading.failures:
                        result.warning = "Some telemetry readings are unavailable"
                    if reading.cpu is None and reading.memory is None and reading.gpu is None:
                        result.warning = "Telemetry unavailable"
                        break
                    line = (canonical(asdict(reading)) + "\n").encode("ascii")
                    if len(line) > remaining:
                        result.warning = "Telemetry output limit reached"
                        break
                    if os.write(fd, line) != len(line):
                        raise OSError
                    remaining -= len(line)
                    result.samples += 1
                    ready.set()
                    if stop.wait(self.interval_s):
                        break
        except Exception:  # noqa: BLE001 - optional telemetry must not affect the job or log raw errors
            result.warning = "Telemetry recording unavailable"
        finally:
            ready.set()

    def _start(self, path: Path, gpu: GPU, result: Recording) -> tuple[Thread, Event, Event]:
        ready = Event()
        stop = Event()
        thread = Thread(target=self._run, args=(path, gpu, ready, stop, result), daemon=True)
        thread.start()
        return thread, ready, stop

    @contextmanager
    def record(self, path: Path, gpu: GPU) -> Iterator[Recording]:
        """Create a fresh telemetry.jsonl under a private directory; never replace a job error."""
        recording = Recording()
        result = Recording()
        try:
            worker = self._start(path, gpu, result)
        except Exception:  # noqa: BLE001 - failure to create a worker is nonfatal
            worker = None

        if worker is None:
            recording.warning = "Telemetry worker unavailable"
            yield recording
            return

        thread, ready, stop = worker
        try:
            if not ready.wait(_WAIT_SECONDS):
                stop.set()
                recording.warning = "Telemetry startup timed out"
            yield recording
        finally:
            stop.set()
            try:
                thread.join(_WAIT_SECONDS)
                if thread.is_alive():
                    recording.warning = "Telemetry shutdown timed out"
            except RuntimeError, OSError:
                recording.warning = "Telemetry shutdown failed"
            recording.samples = result.samples
            recording.warning = recording.warning or result.warning
