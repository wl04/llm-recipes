"""CPU contracts for selecting a single Radiance card from KFD topology."""

import os
import stat
from pathlib import Path

import pytest
from radiance_gpu import radiance_device, radiance_gpu_args


def kfd_node(nodes: Path, number: int, *, target: int, minor: int, unique_id: int) -> None:
    node = nodes / str(number)
    node.mkdir(parents=True)
    (node / "gpu_id").write_text(f"{number + 42}\n")
    (node / "properties").write_text(
        f"vendor_id 4098\ngfx_target_version {target}\ndrm_render_minor {minor}\n"
        f"unique_id {unique_id}\n"
    )


def test_radiance_device_grants_only_target_render_node_when_apu_is_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes = tmp_path / "nodes"
    kfd_node(nodes, 0, target=110003, minor=128, unique_id=47)
    kfd_node(nodes, 2, target=120001, minor=131, unique_id=0x0123456789ABCDEF)
    device_info = {
        Path("/dev/kfd"): (109, os.makedev(235, 0)),
        Path("/dev/dri/renderD131"): (986, os.makedev(226, 131)),
    }
    read_stat = Path.stat

    def device_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path not in device_info:
            return read_stat(path, follow_symlinks=follow_symlinks)
        group, device = device_info[path]
        return os.stat_result(
            (stat.S_IFCHR | 0o660, 0, 0, 1, 0, group, 0, 0, 0, 0), {"st_rdev": device}
        )

    monkeypatch.setattr(Path, "stat", device_stat)

    selected = radiance_device(nodes)

    assert radiance_gpu_args(selected) == [
        "--group-add",
        "109",
        "--group-add",
        "986",
        "--device=/dev/kfd",
        "--device=/dev/dri/renderD131",
        "--env",
        "ROCR_VISIBLE_DEVICES=GPU-0123456789abcdef",
    ]


@pytest.mark.parametrize("problem", ["missing", "ambiguous", "no UUID"])
def test_radiance_device_rejects_unbound_target_before_using_any_gpu(
    tmp_path: Path, problem: str
) -> None:
    nodes = tmp_path / "nodes"
    kfd_node(nodes, 0, target=110003, minor=128, unique_id=47)
    if problem == "ambiguous":
        kfd_node(nodes, 1, target=120001, minor=129, unique_id=2)
        kfd_node(nodes, 2, target=120001, minor=130, unique_id=3)
    elif problem == "no UUID":
        kfd_node(nodes, 1, target=120001, minor=129, unique_id=0)

    with pytest.raises(ValueError, match="gfx1201"):
        radiance_device(nodes)
