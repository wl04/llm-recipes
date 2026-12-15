"""Check the compiled engine and the target GPU without model weights."""

import argparse
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

import torch  # pyright: ignore[reportMissingImports]


def gpu_identity(lock: dict[str, str]) -> dict[str, int | str]:
    devices = [torch.cuda.get_device_properties(i) for i in range(torch.cuda.device_count())]
    matches = [
        (index, device)
        for index, device in enumerate(devices)
        if device.gcnArchName.partition(":")[0] == lock["gpu_arch"]
    ]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {lock['gpu_arch']} device, found {devices}")
    index, device = matches[0]
    return {"index": index, "gpu": device.name, "arch": device.gcnArchName}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", action="store_true")
    mode.add_argument("--device-info", action="store_true")
    args = parser.parse_args()
    try:
        lock = json.loads(Path("/opt/build/versions.lock.json").read_text())
    except (OSError, ValueError) as error:
        parser.exit(1, f"Invalid image build lock: {error}\n")
    if torch.__version__ != lock["torch_version"]:
        raise RuntimeError(
            f"Image locks Torch {lock['torch_version']}, found {torch.__version__}; "
            "rebuild the image"
        )
    python = ".".join(map(str, sys.version_info[:2]))
    if python != lock["python_version"]:
        raise RuntimeError(
            f"Image locks Python {lock['python_version']}, found {python}; rebuild the image"
        )
    if args.device_info:
        print(json.dumps(gpu_identity(lock)))
        return
    spec = importlib.util.find_spec("exllamav3_ext")
    if spec is None or not (spec.origin or "").endswith(
        tuple(importlib.machinery.EXTENSION_SUFFIXES)
    ):
        raise RuntimeError("Missing compiled extension")
    print("Compiled extension:", spec.origin)
    if args.build_only:
        print("Build artifact check: PASS; GPU execution pending")
        sys.exit(0)
    gpu = gpu_identity(lock)
    device = f"cuda:{gpu['index']}"
    torch.cuda.set_device(device)
    # These imports are the importability smoke test; keep them despite being unused.
    import exllamav3_ext  # noqa: F401  # pyright: ignore[reportMissingImports]
    import exllamav3  # noqa: F401  # pyright: ignore[reportMissingImports]
    from exllamav3.architecture.dflash2 import DFlash2Model  # noqa: F401  # pyright: ignore[reportMissingImports]

    sys.path.insert(0, "/opt/src/tabbyAPI")
    from common.config_models import TabbyConfigModel  # noqa: F401  # pyright: ignore[reportMissingImports]

    x = torch.ones((1024, 1024), device=device)
    y = x @ x
    torch.cuda.synchronize()
    if not torch.all(y == 1024).item():
        raise RuntimeError("GPU matrix multiplication produced wrong results")
    print("Python:", sys.version.split()[0])
    print("PyTorch:", torch.__version__, "HIP:", torch.version.hip)
    print("GPU:", gpu["gpu"])
    print("ExLlamaV3 extension, DFlash2 architecture, TabbyAPI schema imports: PASS")
    print("GPU matrix multiplication: PASS")
    print("Model loading, generation, and DFlash2 drafting remain to be tested.")


if __name__ == "__main__":
    main()
