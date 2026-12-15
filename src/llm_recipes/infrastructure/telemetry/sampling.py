"""Host-wide counters and AMD device readings, never process estimates."""

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.application.contracts import GPU
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.hardware import LinuxHost

_UINT64 = (1 << 64) - 1


@dataclass(frozen=True, slots=True)
class CPU:
    """Aggregate /proc/stat counters. Guest time is included in user time."""

    busy_ticks: int
    total_ticks: int


@dataclass(frozen=True, slots=True)
class Memory:
    available_bytes: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class Device:
    pci: str
    device: str
    unique_id: int
    busy_percent: int | None
    vram_used_bytes: int | None
    vram_total_bytes: int


@dataclass(frozen=True, slots=True)
class Sample:
    monotonic_ns: int
    host: str | None
    cpu: CPU | None
    memory: Memory | None
    gpu: Device | None
    failures: tuple[str, ...]


def _read(path: Path, limit: int, *, first_line: bool = False) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        content = stream.readline(limit + 1) if first_line else stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError
    return content.decode("ascii").strip()


def _unsigned(text: str, maximum: int = _UINT64) -> int:
    if not re.fullmatch("[0-9]{1,20}", text) or (value := int(text)) > maximum:
        raise ValueError
    return value


def _cpu(root: Path) -> CPU:
    label, *values = _read(root / "proc/stat", 512, first_line=True).split()
    if label != "cpu" or not 8 <= len(values) <= 10:
        raise ValueError
    ticks = [_unsigned(value) for value in values]
    total = sum(ticks[:8])
    if not total:
        raise ValueError
    return CPU(total - ticks[3] - ticks[4], total)


def _memory(root: Path) -> Memory:
    content = _read(root / "proc/meminfo", 65536)

    def size(key: str) -> int:
        (value,) = re.findall(rf"^{key}: +([0-9]+) kB$", content, re.MULTILINE)
        return _unsigned(value, _UINT64 // 1024) * 1024

    total = size("MemTotal")
    available = size("MemAvailable")
    if total == 0 or available > total:
        raise ValueError
    return Memory(available, total)


def _observe[T](failures: list[str], source: str, read: Callable[[], T]) -> T | None:
    try:
        return read()
    except Problem as error:
        reason = error.reason
    except PermissionError:
        reason = Reason.DENIED
    except FileNotFoundError:
        reason = Reason.MISSING
    except ValueError:
        reason = Reason.INVALID
    except Exception:  # noqa: BLE001 - isolate optional probes without exposing diagnostics
        reason = Reason.UNAVAILABLE
    failures.append(f"{source}:{reason}")
    return None


def _gpu(host: LinuxHost, expected: GPU, identity: str | None, failures: list[str]) -> Device:
    current = next((gpu for gpu in host.gpus() if gpu == expected), None)
    if current is None or current.host != identity:
        raise Problem(Reason.CHANGED, "GPU identity mismatch")
    if not (0 <= current.unique_id <= _UINT64 and 0 < current.vram_bytes <= _UINT64):
        raise ValueError
    directory = host.root / "sys/bus/pci/devices" / current.pci
    busy = _observe(
        failures, "busy_percent", lambda: _unsigned(_read(directory / "gpu_busy_percent", 64), 100)
    )
    used = _observe(
        failures,
        "vram_used_bytes",
        lambda: _unsigned(_read(directory / "mem_info_vram_used", 64), current.vram_bytes),
    )
    if current not in host.gpus():
        raise Problem(Reason.CHANGED, "GPU changed during sampling")
    return Device(current.pci, current.device, current.unique_id, busy, used, current.vram_bytes)


def sample(host: LinuxHost, gpu: GPU) -> Sample:
    """Read independent metrics and identify unavailable sources by safe reason codes."""
    timestamp = time.monotonic_ns()
    failures: list[str] = []
    identity = _observe(failures, "host", host.identity)
    cpu = _observe(failures, "cpu", lambda: _cpu(host.root))
    memory = _observe(failures, "memory", lambda: _memory(host.root))
    device = _observe(failures, "gpu", lambda: _gpu(host, gpu, identity, failures))
    return Sample(timestamp, identity, cpu, memory, device, tuple(failures))
