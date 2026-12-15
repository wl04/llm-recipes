"""CPU-only checks for the device probes shipped in the two PyTorch images."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

RUNTIMES = Path(__file__).resolve().parents[1] / "runtimes"


@pytest.fixture(params=["comfyui", "exllamav3-tabbyapi"])
def image_probe(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Mock:
    torch = Mock()
    torch.__version__ = "2.15.0+rocm10.2.0"
    monkeypatch.setitem(sys.modules, "torch", torch)
    probe = runpy.run_path(str(RUNTIMES / request.param / "container/check_image.py"))

    def probe_devices(architectures: list[str]) -> object:
        devices = [
            SimpleNamespace(name=f"GPU {i}", gcnArchName=arch)
            for i, arch in enumerate(architectures)
        ]
        torch.cuda.device_count.return_value = len(devices)
        torch.cuda.get_device_properties.side_effect = devices.__getitem__
        return probe["gpu_identity"]({"gpu_arch": "gfx1201"})

    return Mock(side_effect=probe_devices)


def test_gpu_identity_selects_unique_architecture_regardless_of_name(image_probe: Mock) -> None:
    selected = image_probe(["gfx1036", "gfx1201:sramecc-:xnack-"])

    assert selected["index"] == 1
    assert selected["gpu"] == "GPU 1"


@pytest.mark.parametrize("architectures", [[], ["gfx1200"], ["gfx1201", "gfx1201:xnack-"]])
def test_gpu_identity_rejects_missing_or_ambiguous_architecture(
    image_probe: Mock, architectures: list[str]
) -> None:
    with pytest.raises(RuntimeError, match="gfx1201"):
        image_probe(architectures)
