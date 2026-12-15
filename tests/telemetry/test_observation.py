from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Workspace
from llm_recipes.domain.contracts import Reason
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_cli import call
from tests.instances.test_lifecycle import prepared, start


@pytest.mark.parametrize("available", [True, False])
def test_monitor_reports_host_wide_readings_without_tool_or_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    runner = External()
    app, profile = prepared(tmp_path, runner)
    live = start(app, profile)
    before = app.jobs.recent()
    effects = list(runner.effects)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    monkeypatch.setattr(Hardware, "identity", lambda _: DEVICE.host)
    if available:
        (tmp_path / "proc").mkdir()
        (tmp_path / "proc/stat").write_text("cpu  50 5 15 200 10 6 4 10 22 1\n")
        (tmp_path / "proc/meminfo").write_text("MemTotal:  16384 kB\nMemAvailable:  4096 kB\n")
        gpu = tmp_path / "sys/bus/pci/devices" / DEVICE.pci
        gpu.mkdir(parents=True)
        (gpu / "gpu_busy_percent").write_text("0\n")
        (gpu / "mem_info_vram_used").write_text("4096\n")

    snapshot = app.observe(Workspace.INSTANCES, "monitor:" + live.key)
    result = call(tmp_path, "monitor", live.key)

    (row,) = snapshot.rows
    assert row.key == live.key
    assert row.label == "Host-wide resources"
    assert result["rows"][0]["key"] == live.key
    details = dict(row.details)
    assert details["device"] == DEVICE.claim
    assert dict(result["rows"][0]["details"])["device"] == DEVICE.claim
    if available:
        assert details["gpu_busy_percent"] == 0
        assert details["vram_used_bytes"] == 4096
        assert details["memory_available_bytes"] == 4194304
        assert details["cpu_total_ticks"] == 300
        assert row.state == "Observed"
    else:
        assert details["gpu_busy_percent"] is None
        assert details["cpu_total_ticks"] is None
        assert details["unavailable"]
        assert row.state == "Incomplete"
    assert app.jobs.recent() == before
    assert runner.effects == effects
    runner.processes[live.container].status = "exited"
    stale = app.observe(Workspace.INSTANCES, "monitor:" + live.key)
    assert stale.problem == Reason.CHANGED
    assert not stale.rows
    assert call(tmp_path, "monitor", live.key, status=3)["reason"] == "changed"
