import hashlib
from pathlib import Path
from unittest.mock import Mock

import comfyui_upgrade
import pytest

TRUSTED = (
    "torch @ https://trusted.invalid/torch.whl\ntorchvision @ https://trusted.invalid/vision.whl\n"
)
PIN = "numpy==2.1.0 --hash=sha256:" + "a" * 64 + "\n"


@pytest.mark.parametrize(
    "requirement",
    [
        "--extra-index-url https://other.invalid/simple",
        "-r extras.txt",
        "numpy @ https://other.invalid/numpy.whl",
        "./numpy",
        "torch>=2.16",
    ],
)
def test_resolver_inputs_refuses_unreviewed_requirements_from_upstream(requirement: str) -> None:
    with pytest.raises(ValueError, match=r"ComfyUI requirement|AMD image"):
        comfyui_upgrade.resolver_inputs(requirement, TRUSTED)


@pytest.mark.parametrize("pin", ["numpy==2.0.0", "torch==2.15 --hash=sha256:" + "b" * 64])
def test_wheel_lock_refuses_unhashed_or_framework_pins(pin: str) -> None:
    with pytest.raises(ValueError, match="hashed pins and omit Torch/vision"):
        comfyui_upgrade.validate_wheel_lock(PIN + pin + "\n")


def test_resolve_dependencies_compiles_changed_overlay_against_previous_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "requirements.in").write_text(TRUSTED + "numpy\n")
    (tmp_path / "requirements.lock").write_text(PIN)
    new_lock = PIN + "Pillow==11.0.0 --hash=sha256:" + "b" * 64 + "\n"
    compile_wheels = Mock(return_value=(new_lock, "uv 0.11.20"))
    monkeypatch.setattr(comfyui_upgrade, "compile_wheels", compile_wheels)

    files, resolver = comfyui_upgrade.resolve_dependencies(
        "numpy\ntorch\nPillow>=10\ntorchvision\n",
        tmp_path,
        tmp_path,
        hashlib.sha256(PIN.encode()).hexdigest(),
        "3.12",
    )

    inputs = TRUSTED + "Pillow>=10\nnumpy\n"
    compile_wheels.assert_called_once_with(inputs, PIN, "3.12")
    assert files == {"requirements.in": inputs, "requirements.lock": new_lock}
    assert resolver == "uv 0.11.20"
