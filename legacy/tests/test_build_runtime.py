import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import build_runtime
import pytest


@pytest.mark.parametrize("selector", ["default", "--recipe", "--version"])
def test_build_uses_selected_comfyui_dependencies_and_checks_by_id(
    selector: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    shutil.copytree(build_runtime.ROOT / "runtimes/comfyui", tmp_path / "runtimes/comfyui")
    shutil.copytree(build_runtime.ROOT / "recipes/comfyui", tmp_path / "recipes/comfyui")
    monkeypatch.setattr(build_runtime, "ROOT", tmp_path)
    monkeypatch.setattr(build_runtime, "repository_revision", lambda root: "test")
    monkeypatch.setattr(build_runtime, "gpu_groups", lambda: [123])
    manifest = json.loads((tmp_path / "recipes/comfyui/config/launch.json").read_text())
    release = manifest["runtime"]
    root = tmp_path / "runtimes/comfyui/container"
    pins = root if selector == "default" else tmp_path / "runtimes" / release / "container"
    dependencies = (root / "requirements.lock").read_bytes()
    if pins != root:
        dependencies = b"candidate dependencies\n"
    (pins / "requirements.lock").write_bytes(dependencies)
    lock_path = pins / "versions.lock.json"
    lock = json.loads(lock_path.read_text())
    lock["requirements_sha256"] = hashlib.sha256(dependencies).hexdigest()
    lock_path.write_text(json.dumps(lock))
    calls = []
    image_id = "sha256:" + "a" * 64

    def docker(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[2] == "build":
            context = Path(command[-1])
            assert (context / "versions.lock.json").read_bytes() == lock_path.read_bytes()
            assert (context / "requirements.lock").read_bytes() == dependencies
            Path(command[command.index("--iidfile") + 1]).write_text(image_id)
        return subprocess.CompletedProcess(command, 0, stdout=image_id)

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(
        build_runtime, "run_guarded_build", lambda command, **_: docker(command).returncode
    )
    target = "comfyui" if selector == "--recipe" else Path(release).name
    selection = [] if selector == "default" else [selector, target]

    assert build_runtime.main(["comfyui", *selection, "--tag", "local-test", "--check"]) == 0

    assert calls[0][-2].startswith("llm-recipes-build:")
    assert any(
        command[2:4] == ["image", "tag"] and command[-1].endswith(":local-test")
        for command in calls
    )
    assert calls[-1] == build_runtime.image_check_command(image_id, [123])
    assert "--mount" not in calls[-1]


def test_build_refuses_comfyui_dependency_drift_before_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    shutil.copytree(build_runtime.ROOT / "runtimes/comfyui", tmp_path / "runtimes/comfyui")
    monkeypatch.setattr(build_runtime, "ROOT", tmp_path)
    monkeypatch.setattr(build_runtime, "repository_revision", lambda root: "test")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Docker ran"))
    (tmp_path / "runtimes/comfyui/container/requirements.lock").write_text("drift\n")

    with pytest.raises(SystemExit) as error:
        build_runtime.main(["comfyui"])

    assert error.value.code == 1
    assert "requirements.lock" in capsys.readouterr().err
