"""Check the locked ComfyUI image and RX 9070 XT without model weights."""

import argparse
import importlib
import json
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

import torch  # pyright: ignore[reportMissingImports]

SOURCE = Path("/opt/src/ComfyUI")
BUILD_LOCK = Path("/opt/build/versions.lock.json")


def gpu_identity(lock: dict[str, Any]) -> dict[str, int | str]:
    devices = [torch.cuda.get_device_properties(i) for i in range(torch.cuda.device_count())]
    matches = [
        (index, device)
        for index, device in enumerate(devices)
        if lock["gpu_name"] in device.name and device.gcnArchName.split(":")[0] == lock["gpu_arch"]
    ]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {lock['gpu_name']} ({lock['gpu_arch']}), found {devices}")
    index, device = matches[0]
    return {
        "index": index,
        "gpu": device.name,
        "arch": device.gcnArchName,
        "torch": torch.__version__,
        "hip": torch.version.hip,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", action="store_true")
    mode.add_argument("--device-info", action="store_true")
    args = parser.parse_args()
    try:
        lock = json.loads(BUILD_LOCK.read_text())
    except (OSError, ValueError) as error:
        parser.exit(1, f"Invalid image build lock: {error}\n")
    sys.path.insert(0, str(SOURCE))
    for key, actual in (
        ("python_version", f"{sys.version_info.major}.{sys.version_info.minor}"),
        ("torch_version", torch.__version__),
        ("torchvision_version", version("torchvision")),
        ("comfyui_version", importlib.import_module("comfyui_version").__version__),
    ):
        if actual != lock[key]:
            raise RuntimeError(f"Image locks {key}={lock[key]}, found {actual}; rebuild the image")
    if not torch.version.hip or torch.version.cuda:
        raise RuntimeError("Image does not use AMD HIP PyTorch")
    if args.device_info:
        print(json.dumps(gpu_identity(lock)))
        return
    for name in (
        "torchvision",
        "torchsde",
        "transformers",
        "comfy_aimdo.control",
        "comfy_kitchen",
        "comfyui_frontend_package",
        "folder_paths",
    ):
        importlib.import_module(name)
    if args.build_only:
        print("Locked versions and imports: PASS; GPU execution pending")
        return
    gpu = gpu_identity(lock)
    device = f"cuda:{gpu['index']}"
    torch.cuda.set_device(device)
    matrix = torch.ones((512, 512), device=device)
    result = matrix @ matrix
    torch.cuda.synchronize()
    if not (result == 512).all().item():
        raise RuntimeError("HIP matrix multiplication produced wrong results")
    importlib.import_module("comfy.sd")
    print(json.dumps(gpu))
    print("ComfyUI imports and HIP matrix multiplication: PASS; generation pending")


if __name__ == "__main__":
    main()
