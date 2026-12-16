"""Check locked ROCm dependencies and probe HIP outside the serving process."""

import argparse
import importlib
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path


def selected_index(architectures: list[str], expected: str) -> int:
    indices = [i for i, arch in enumerate(architectures) if arch.partition(":")[0] == expected]
    if len(indices) != 1:
        raise RuntimeError(f"Expected one {expected} device")
    return indices[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base", action="store_true")
    mode.add_argument("--build-only", action="store_true")
    mode.add_argument("--device-info", action="store_true")
    args = parser.parse_args()
    lock = json.loads(Path("/opt/build/versions.lock.json").read_bytes())
    torch = importlib.import_module("torch")
    python = ".".join(map(str, sys.version_info[:2]))
    if python != lock["python_version"] or torch.__version__ != lock["torch_version"]:
        raise RuntimeError("Expected locked Python and ROCm Torch versions")
    if args.base:
        return
    spec = importlib.util.find_spec("exllamav3_ext")
    if not spec or not (spec.origin or "").endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)):
        raise RuntimeError("Missing compiled ExLlamaV3 extension")
    if args.device_info:
        cuda = torch.cuda
        arches = [cuda.get_device_properties(i).gcnArchName for i in range(cuda.device_count())]
        print(selected_index(arches, lock["gpu_arch"]))


if __name__ == "__main__":
    main()
