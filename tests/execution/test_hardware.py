from pathlib import Path

import pytest

from llm_recipes.application.diagnostics import Doctor
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.hardware import LinuxHost, Node


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


PCI = "sys/bus/pci/devices/0000:04:00.0"
KFD = "sys/class/kfd/kfd/topology/nodes/1/properties"


@pytest.fixture
def host(tmp_path: Path) -> LinuxHost:
    put(tmp_path / "etc/machine-id", "ab" * 16)
    put(tmp_path / PCI / "vendor", "0x1002")
    put(tmp_path / PCI / "class", "0x030000")
    put(tmp_path / PCI / "device", "0x7550")
    put(tmp_path / PCI / "drm/renderD130/dev", "226:130")
    put(tmp_path / "sys/class/kfd/kfd/dev", "235:0")
    put(tmp_path / PCI / "mem_info_vram_total", "17179869184")
    put(tmp_path / KFD, "drm_render_minor 130\ngfx_target_version 120001\nunique_id 123\n")
    (tmp_path / PCI / "driver").symlink_to("../../drivers/amdgpu")
    nodes = {"kfd": Node("235:0", 44), "renderD130": Node("226:130", 109)}
    return LinuxHost(tmp_path, lambda p: nodes[p.name])


def test_gpus_resolves_host_identity_and_capabilities_when_render_index_sparse(
    host: LinuxHost,
) -> None:
    (gpu,) = host.gpus()

    assert gpu.pci == "0000:04:00.0"
    assert gpu.gfx == "gfx1201"
    assert gpu.vram_bytes == 17179869184
    assert gpu.groups == (44, 109)
    assert gpu.render == "/dev/dri/renderD130"
    assert "ab" * 16 not in repr(gpu)


def test_gpus_rejects_substituted_kfd_despite_matching_misc_device(host: LinuxHost) -> None:
    put(host.root / "sys/class/kfd/kfd/dev", "240:0")
    put(host.root / "sys/class/misc/kfd/dev", "235:0")

    with pytest.raises(Problem) as error:
        host.gpus()

    assert error.value.reason == Reason.CHANGED


@pytest.mark.parametrize(
    ("failure", "reason"), [(FileNotFoundError, Reason.MISSING), (PermissionError, Reason.DENIED)]
)
def test_gpus_reports_kfd_access_failure_when_device_unavailable(
    host: LinuxHost, failure: type[OSError], reason: Reason
) -> None:
    def node(path: Path) -> Node:
        if path == host.root / "dev/kfd":
            raise failure
        return host.node(path)

    with pytest.raises(Problem) as error:
        LinuxHost(host.root, node).gpus()

    assert error.value.reason == reason


def test_gpus_changes_identity_when_hardware_replaced_at_same_address(
    host: LinuxHost, tmp_path: Path
) -> None:
    (old,) = host.gpus()
    put(tmp_path / KFD, "drm_render_minor 130\ngfx_target_version 120001\nunique_id 456")

    (new,) = host.gpus()

    assert new != old
    assert new.claim == old.claim


def test_gpus_blocks_when_render_node_reassigned(tmp_path: Path, host: LinuxHost) -> None:
    put(tmp_path / PCI / "drm/renderD130/dev", "226:128")

    with pytest.raises(Problem) as error:
        host.gpus()

    assert error.value.reason == Reason.CHANGED


def test_gpus_rejects_incomplete_inventory_when_driver_data_invalid(
    host: LinuxHost, tmp_path: Path
) -> None:
    put(tmp_path / PCI / "mem_info_vram_total", "unknown")

    with pytest.raises(Problem) as error:
        host.gpus()

    assert error.value.reason == Reason.FAILED


def test_diagnose_keeps_denied_device_distinct_from_missing_storage_when_offline(
    host: LinuxHost, tmp_path: Path
) -> None:
    def denied(_: Path) -> Node:
        raise PermissionError

    storage = tmp_path / "missing"
    checks = LinuxHost(host.root, denied).checks(storage, optional_tools=("pi",))

    results = {f.subject: f for f in Doctor(lambda *_: checks).diagnose("system")}

    assert results["gpu"].reason == Reason.DENIED
    assert results["storage"].reason == Reason.MISSING
    assert results["pi"].severity == "info"
    assert not storage.exists()


def test_diagnose_detects_conflicting_port_without_binding_when_listening(tmp_path: Path) -> None:
    put(
        tmp_path / "proc/net/tcp",
        "sl local_address rem_address st\n0: 00000000:1F90 00000000:0000 0A\n",
    )
    put(tmp_path / "proc/net/tcp6", "sl local_address remote_address st\n")
    checks = LinuxHost(tmp_path).checks(tmp_path, ports=(8080, 8081))

    results = {f.subject: f for f in Doctor(lambda *_: checks).diagnose("system")}

    assert results["port:8080"].reason == Reason.CONFLICT
    assert results["port:8081"].reason is None
    assert results["storage"].reason is None


def test_diagnose_fails_closed_when_listener_table_malformed(tmp_path: Path) -> None:
    put(tmp_path / "proc/net/tcp", "sl local_address rem_address st\n0: invalid 0 0A\n")
    checks = LinuxHost(tmp_path).checks(tmp_path, ports=(8080,))

    results = {f.subject: f for f in Doctor(lambda *_: checks).diagnose("system")}

    assert results["port:8080"].reason == Reason.FAILED


def test_gpus_does_not_report_empty_when_pci_vendor_unreadable(
    host: LinuxHost, tmp_path: Path
) -> None:
    put(tmp_path / PCI / "vendor", "")

    with pytest.raises(Problem) as error:
        host.gpus()

    assert error.value.reason == Reason.FAILED
