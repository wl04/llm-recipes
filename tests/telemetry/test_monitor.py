import json
import stat
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread, current_thread

import pytest

from llm_recipes.application.contracts import GPU
from llm_recipes.infrastructure.hardware import LinuxHost, Node
from llm_recipes.infrastructure.telemetry import Monitor

PCI = "sys/bus/pci/devices/0000:04:00.0"
KFD = "sys/class/kfd/kfd/topology/nodes/1/properties"


@pytest.fixture
def host(tmp_path: Path) -> LinuxHost:
    root = tmp_path / "host"
    files = {
        "etc/machine-id": "ab" * 16,
        "proc/stat": "cpu  50 5 15 200 10 6 4 10 22 1\ncpu0 1 2 3 4",
        "proc/meminfo": "MemTotal:  16384 kB\nMemAvailable:  4096 kB",
        f"{PCI}/vendor": "0x1002",
        f"{PCI}/class": "0x030000",
        f"{PCI}/device": "0x7550",
        f"{PCI}/drm/renderD130/dev": "226:130",
        f"{PCI}/mem_info_vram_total": "17179869184",
        f"{PCI}/mem_info_vram_used": "536870912",
        f"{PCI}/gpu_busy_percent": "42",
        "sys/class/misc/kfd/dev": "235:0",
        KFD: "drm_render_minor 130\ngfx_target_version 120001\nunique_id 123",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n")
    (root / PCI / "driver").symlink_to("../../drivers/amdgpu")
    nodes = {"kfd": Node("235:0", 44), "renderD130": Node("226:130", 109)}
    return LinuxHost(root, lambda path: nodes[path.name])


@pytest.fixture
def gpu(host: LinuxHost) -> GPU:
    (device,) = host.gpus()
    return device


@pytest.fixture
def output(tmp_path: Path) -> Path:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    return directory / "telemetry.jsonl"


def test_record_captures_private_initial_evidence_when_scope_is_short(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    with Monitor(host, interval_s=60).record(output, gpu) as recording:
        initial = output.read_text()

    assert recording.samples == 1
    assert recording.warning == ""
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert output.read_text() == initial
    assert initial.endswith("\n")
    evidence = json.loads(initial)
    assert evidence["monotonic_ns"] > 0
    assert evidence["host"] == gpu.host
    assert evidence["cpu"] == {"busy_ticks": 90, "total_ticks": 300}
    assert evidence["memory"] == {"available_bytes": 4194304, "total_bytes": 16777216}
    assert evidence["gpu"] == {
        "pci": gpu.pci,
        "device": "0x7550",
        "unique_id": 123,
        "busy_percent": 42,
        "vram_used_bytes": 536870912,
        "vram_total_bytes": 17179869184,
    }
    assert evidence["failures"] == []
    assert "ab" * 16 not in initial


@pytest.mark.parametrize(
    ("path", "content", "source"),
    [
        ("proc/stat", "cpu0 50 5 15 200 10 6 4 10", "cpu"),
        ("proc/stat", "cpu 0 0 0 0 0 0 0 0", "cpu"),
        ("proc/stat", "cpu 50 -5 15 200 10 6 4 10", "cpu"),
        ("proc/stat", "cpu 1 1 1 1 1 1 1 1" + " " * 65536, "cpu"),
        ("proc/meminfo", "MemTotal: 12 kB\nMemAvailable: 13 kB", "memory"),
        ("proc/meminfo", "MemTotal: 12 kB\nMemAvailable: 1 MB", "memory"),
        ("proc/meminfo", "MemTotal: 12 kB\nMemAvailable: 1 kB\nMemAvailable: 1 kB", "memory"),
    ],
)
def test_sample_isolates_invalid_proc_values_when_other_sources_work(
    host: LinuxHost, gpu: GPU, path: str, content: str, source: str
) -> None:
    (host.root / path).write_text(content)

    sample = Monitor(host).sample(gpu)

    assert getattr(sample, source) is None
    assert sample.gpu is not None
    assert sample.gpu.busy_percent == 42
    assert sample.failures == (f"{source}:invalid",)


def test_record_preserves_real_zero_when_metrics_are_missing_or_malformed(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    (host.root / "proc/stat").unlink()
    (host.root / PCI / "gpu_busy_percent").write_text("0")
    (host.root / PCI / "mem_info_vram_used").write_text("17179869185")

    with Monitor(host, interval_s=60).record(output, gpu) as recording:
        pass

    assert recording.samples == 1
    assert recording.warning
    evidence = json.loads(output.read_text())
    assert evidence["cpu"] is None
    assert evidence["gpu"]["busy_percent"] == 0
    assert evidence["gpu"]["vram_used_bytes"] is None
    assert set(evidence["failures"]) == {"cpu:missing", "vram_used_bytes:invalid"}


@pytest.mark.parametrize("busy", ["101", "-1", "NaN", "1_0", "1" * 65537, "sensitive"])
def test_sample_keeps_vram_when_busy_percentage_is_invalid(
    host: LinuxHost, gpu: GPU, busy: str
) -> None:
    (host.root / PCI / "gpu_busy_percent").write_text(busy)

    sample = Monitor(host).sample(gpu)

    assert sample.gpu is not None
    assert sample.gpu.busy_percent is None
    assert sample.gpu.vram_used_bytes == 536870912
    assert sample.failures == ("busy_percent:invalid",)
    assert "sensitive" not in repr(sample)


def test_sample_omits_gpu_when_same_pci_has_changed_identity(host: LinuxHost, gpu: GPU) -> None:
    (host.root / KFD).write_text("drm_render_minor 130\ngfx_target_version 120001\nunique_id 456")

    sample = Monitor(host).sample(gpu)

    assert sample.gpu is None
    assert sample.failures == ("gpu:changed",)
    assert sample.cpu is not None
    assert sample.memory is not None


def test_record_omits_untrusted_identity_when_pci_is_a_path(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    forged = replace(gpu, pci="../../sensitive")

    with Monitor(host, interval_s=60).record(output, forged) as recording:
        pass

    assert recording.warning
    assert recording.samples == 1
    assert "sensitive" not in recording.warning + output.read_text()
    assert json.loads(output.read_text())["gpu"] is None


def test_record_keeps_host_evidence_when_gpu_access_is_denied(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    def deny(path: Path) -> Node:
        raise PermissionError(f"sensitive {path}")

    with Monitor(LinuxHost(host.root, deny), interval_s=60).record(output, gpu) as recording:
        pass

    assert recording.samples == 1
    assert recording.warning
    assert "sensitive" not in recording.warning + output.read_text()
    evidence = json.loads(output.read_text())
    assert evidence["failures"] == ["gpu:denied"]
    assert evidence["gpu"] is None
    assert evidence["cpu"] is not None


def test_record_reports_no_samples_when_no_sources_are_available(
    tmp_path: Path, gpu: GPU, output: Path
) -> None:
    with Monitor(LinuxHost(tmp_path / "empty")).record(output, gpu) as recording:
        result = 42

    assert result == 42
    assert recording.samples == 0
    assert recording.warning
    assert not output.read_bytes()


@pytest.mark.parametrize("kind", ["existing", "link", "parent", "ancestor", "public", "missing"])
def test_record_skips_unsafe_outputs_without_changing_outcome(
    host: LinuxHost, gpu: GPU, output: Path, kind: str, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.write_text("untouched")
    path = output
    if kind == "existing":
        output.write_text("untouched")
    elif kind == "link":
        output.symlink_to(target)
    elif kind in {"parent", "ancestor"}:
        alias = tmp_path / "alias"
        alias.symlink_to(output.parent if kind == "parent" else tmp_path)
        path = alias / output.name if kind == "parent" else alias / "private" / output.name
    elif kind == "public":
        output.parent.chmod(0o750)
    else:
        output.parent.rmdir()

    with Monitor(host).record(path, gpu) as recording:
        result = 42

    assert result == 42
    assert recording.samples == 0
    assert recording.warning
    assert target.read_text() == "untouched"
    if kind in {"existing", "link"}:
        assert output.read_text() == "untouched"
    else:
        assert not output.exists()


def test_record_propagates_body_exception_even_when_output_is_denied(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    output.touch()
    failure = PermissionError("body failure")

    with pytest.raises(PermissionError) as caught, Monitor(host).record(output, gpu) as recording:
        raise failure

    assert caught.value is failure
    assert recording.warning
    assert recording.samples == 0


def test_record_stops_after_periodic_samples_when_body_is_cancelled(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    second_row = Event()
    threads: list[Thread] = []

    def observe(path: Path) -> Node:
        if path.name == "kfd":
            threads.append(current_thread())
            if len(output.read_bytes().splitlines()) >= 2:
                second_row.set()
        return host.node(path)

    def cancel() -> None:
        assert second_row.wait(2)
        raise KeyboardInterrupt

    monitor = Monitor(LinuxHost(host.root, observe), interval_s=0.01)
    with pytest.raises(KeyboardInterrupt), monitor.record(output, gpu) as recording:
        cancel()

    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert len(rows) == recording.samples >= 2
    assert rows[0]["monotonic_ns"] < rows[1]["monotonic_ns"]
    assert all(not thread.is_alive() for thread in threads)


def test_record_refuses_partial_line_when_budget_is_too_small(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    with Monitor(host, max_bytes=32).record(output, gpu) as recording:
        pass

    assert recording.samples == 0
    assert "limit" in recording.warning
    assert output.read_bytes() == b""


def test_sample_discards_gpu_when_device_changes_during_probe(host: LinuxHost, gpu: GPU) -> None:
    def change_device(path: Path) -> Node:
        (host.root / PCI / "device").write_text("0x1234")
        return host.node(path)

    sample = Monitor(LinuxHost(host.root, change_device)).sample(gpu)

    assert sample.gpu is None
    assert sample.failures == ("gpu:changed",)


def test_record_skips_late_evidence_when_a_probe_stalls(
    host: LinuxHost, gpu: GPU, output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = Event()
    release = Event()
    workers: list[Thread] = []

    def stall(path: Path) -> Node:
        if path.name == "kfd" and output.stat().st_size:
            workers.append(current_thread())
            blocked.set()
            release.wait(2)
        return host.node(path)

    monitor = Monitor(LinuxHost(host.root, stall), interval_s=0.01)
    try:
        with monitor.record(output, gpu) as recording:
            assert blocked.wait(2)
            monkeypatch.setattr("llm_recipes.infrastructure.telemetry._WAIT_SECONDS", 0.01)
    finally:
        release.set()
        for thread in workers:
            thread.join(2)

    assert not any(thread.is_alive() for thread in workers)
    assert recording.samples == 1
    assert "timed out" in recording.warning
    assert len(output.read_text().splitlines()) == 1


def test_record_preserves_body_exception_without_raw_context_when_thread_start_fails(
    host: LinuxHost, gpu: GPU, output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(_thread: Thread) -> None:
        raise RuntimeError("sensitive")

    monkeypatch.setattr(Thread, "start", deny)
    failure = ValueError("benchmark")

    with (
        pytest.raises(ValueError, match="benchmark"),
        Monitor(host).record(output, gpu) as recording,
    ):
        raise failure

    assert failure.__context__ is None
    assert recording.samples == 0
    assert recording.warning
    assert "sensitive" not in recording.warning


def test_record_keeps_outcome_when_sink_fails(
    host: LinuxHost, gpu: GPU, output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(_fd: int, _line: bytes) -> int:
        raise OSError("sensitive")

    monkeypatch.setattr("os.write", deny)

    with Monitor(host).record(output, gpu) as recording:
        outcome = 42

    assert outcome == 42
    assert recording.samples == 0
    assert recording.warning
    assert "sensitive" not in recording.warning
    assert not output.read_bytes()


def test_record_preserves_body_exception_when_thread_join_fails(
    host: LinuxHost, gpu: GPU, output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    join = Thread.join

    def fail_after_join(thread: Thread, timeout: float) -> None:
        join(thread, timeout)
        raise RuntimeError("sensitive")

    monkeypatch.setattr(Thread, "join", fail_after_join)

    with (
        pytest.raises(ValueError, match="benchmark"),
        Monitor(host).record(output, gpu) as recording,
    ):
        raise ValueError("benchmark")

    assert recording.warning
    assert "sensitive" not in recording.warning


def test_record_preserves_complete_rows_when_periodic_writes_reach_budget(
    host: LinuxHost, gpu: GPU, output: Path
) -> None:
    workers: list[Thread] = []

    def observe(path: Path) -> Node:
        workers.append(current_thread())
        return host.node(path)

    monitor = Monitor(LinuxHost(host.root, observe), interval_s=0.01, max_bytes=1024)

    with monitor.record(output, gpu) as recording:
        workers[0].join(2)
        assert not workers[0].is_alive()

    content = output.read_bytes()
    rows = [json.loads(line) for line in content.splitlines()]
    assert len(content) <= 1024
    assert len(rows) == recording.samples >= 1
    assert "limit" in recording.warning
