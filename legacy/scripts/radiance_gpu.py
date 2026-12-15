"""Bind the Radiance profile to one AMD gfx1201 render device."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

_KFD_NODES = Path("/sys/class/kfd/kfd/topology/nodes")
_KFD = Path("/dev/kfd")
_AMD_VENDOR = 0x1002
_GFX1201_TARGET = 120001
_DRM_MAJOR = 226


@dataclass(frozen=True)
class RadianceDevice:
    render: Path
    uuid: str
    groups: tuple[int, ...]


def radiance_device(nodes: Path = _KFD_NODES) -> RadianceDevice:
    """Select an unambiguous gfx1201 device and its ROCr UUID, without initializing a GPU."""
    matches = []
    for node in nodes.iterdir():
        if not node.name.isdecimal() or int((node / "gpu_id").read_text()) == 0:
            continue
        lines = (node / "properties").read_text().splitlines()
        properties = dict(line.split(maxsplit=1) for line in lines)
        vendor = properties.get("vendor_id")
        target = properties.get("gfx_target_version")
        if (vendor, target) == (str(_AMD_VENDOR), str(_GFX1201_TARGET)):
            matches.append(properties)
    if len(matches) != 1:
        raise ValueError(f"Radiance requires one AMD gfx1201 device; found {len(matches)}")
    try:
        minor = int(matches[0]["drm_render_minor"])
        unique_id = int(matches[0]["unique_id"])
    except (KeyError, ValueError) as error:
        raise ValueError("Radiance requires a gfx1201 DRM render minor and ROCr UUID") from error
    if minor < 128 or not 0 < unique_id < 2**64:
        raise ValueError("Radiance requires a valid gfx1201 render minor and ROCr UUID")
    render = Path(f"/dev/dri/renderD{minor}")
    kfd_info = _character_device(_KFD)
    render_info = _character_device(render)
    if (os.major(render_info.st_rdev), os.minor(render_info.st_rdev)) != (_DRM_MAJOR, minor):
        raise ValueError(f"Unexpected DRM device identity at {render}")
    return RadianceDevice(render, f"GPU-{unique_id:016x}", (kfd_info.st_gid, render_info.st_gid))


def _character_device(path: Path) -> os.stat_result:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISCHR(info.st_mode):
        raise ValueError(f"Expected a character device: {path}")
    return info


def radiance_gpu_args(device: RadianceDevice | None) -> list[str]:
    """Grant just the chosen card, or show unresolved device placeholders in a preview."""
    if device is None:
        return [
            "--device=/dev/kfd",
            "--device=/dev/dri/renderD<RADIANCE_RENDER_MINOR>",
            "--env",
            "ROCR_VISIBLE_DEVICES=GPU-<RADIANCE_GPU_UUID>",
        ]
    args = []
    for group in sorted(set(device.groups)):
        args += ["--group-add", str(group)]
    return [
        *args,
        "--device=/dev/kfd",
        f"--device={device.render}",
        "--env",
        f"ROCR_VISIBLE_DEVICES={device.uuid}",
    ]
