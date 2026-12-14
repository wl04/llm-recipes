from dataclasses import replace
from pathlib import Path

import pytest
from preparation_commands import (
    PreparationTarget,
    comfyui_command,
    exl3_command,
    strata_command,
    strata_mtp_source_command,
)


@pytest.fixture
def target(tmp_path: Path) -> PreparationTarget:
    return PreparationTarget(
        recipe=tmp_path / "selected/recipes/example",
        runtime=tmp_path / "selected/runtimes/engine",
        models=tmp_path / "data",
        scripts=tmp_path / "selected/scripts",
        image="sha256:" + "a" * 64,
    )


def test_exl3_command_preserves_selection_without_mutating_files(target: PreparationTarget) -> None:
    command = exl3_command(
        target,
        "download",
        uid=1000,
        gid=1001,
        use_draft=False,
        approved_files=("bundle/model.safetensors",),
        model_lock_sha256="a" * 64,
    )

    assert command[:4] == ["sudo", "docker", "run", "--rm"]
    assert f"type=bind,src={target.recipe},dst=/recipes/example,readonly" in command
    assert f"type=bind,src={target.runtime},dst=/runtime,readonly" in command
    assert f"type=bind,src={target.scripts},dst=/repo-scripts,readonly" in command
    assert f"type=bind,src={target.models},dst=/models,readonly" in command
    assert f"type=bind,src={target.models / 'models'},dst=/models/models" in command
    assert target.image in command
    assert command[-3:] == ["--approved-files", "bundle/model.safetensors", "--no-draft"]
    assert command[command.index("--model-lock-sha256") + 1] == "a" * 64
    assert not any(argument.startswith("--device") for argument in command)
    assert not target.models.exists()


def test_exl3_command_grants_gpu_access_only_for_required_conversion(
    target: PreparationTarget,
) -> None:
    command = exl3_command(target, "quantize-draft", uid=1000, gid=1000, groups=[44, 109])

    assert "--device=/dev/kfd" in command
    assert "--network=none" in command
    assert "HF_HUB_OFFLINE=1" in command
    assert "--device=/dev/dri" in command
    assert "44" in command
    assert "109" in command
    assert command[-1] == "quantize-draft"
    assert f"type=bind,src={target.models},dst=/models,readonly" in command
    assert not any("dst=/models/models" in item for item in command)


def test_exl3_command_keeps_target_only_upgrade_offline_without_gpu(
    target: PreparationTarget,
) -> None:
    command = exl3_command(
        target,
        "upgrade-local",
        uid=1000,
        gid=1000,
        use_draft=False,
        donor="v1.2.3",
        allow_copy=True,
        verify=True,
    )

    assert "--network=none" in command
    assert "--pull=never" in command
    assert "HF_HUB_OFFLINE=1" in command
    assert command[-5:] == ["--donor", "v1.2.3", "--allow-copy", "--verify", "--no-draft"]
    assert not any(argument.startswith("--device") for argument in command)


def test_strata_command_identifies_owned_noninteractive_execution(
    target: PreparationTarget,
) -> None:
    command = strata_command(
        target, uid=1000, gid=1000, operation_id="job-123", noninteractive=True
    )

    assert command[:5] == ["sudo", "-n", "docker", "run", "--rm"]
    assert "llm-recipes-prepare-job-123" in command
    assert "io.llm-recipes.operation=job-123" in command
    assert "io.llm-recipes.recipe=example" in command
    assert "--pull=never" in command
    assert "--inside-container" in command
    assert "PYTHONUNBUFFERED=1" in command
    assert not any(argument.startswith("--device") for argument in command)
    assert not target.models.exists()


@pytest.mark.parametrize("local_only", [True, False])
def test_strata_command_mounts_only_selected_outputs_writable_for_offline_preparation(
    target: PreparationTarget, local_only: bool
) -> None:
    command = strata_command(
        target, uid=1000, gid=1000, local_only=local_only, approved_downloads=()
    )

    assert "--network=none" in command
    assert f"type=bind,src={target.models},dst=/models,readonly" in command
    assert f"type=bind,src={target.models}/recipes/example,dst=/models/recipes/example" in command
    assert f"type=bind,src={target.models}/.cache,dst=/cache" in command
    assert f"type=bind,src={target.models}/.cache,dst=/models/.cache" in command
    assert not target.models.exists()


def test_strata_command_mounts_source_writable_only_for_approved_acquisition(
    target: PreparationTarget,
) -> None:
    path = "models/shared-model/model.gguf"

    command = strata_command(target, uid=1000, gid=1000, approved_downloads=(path,))

    assert "--network=none" not in command
    assert f"type=bind,src={target.models},dst=/models,readonly" in command
    assert f"type=bind,src={target.models / 'models'},dst=/models/models" in command
    assert command[-2:] == ["--allow-download", path]


@pytest.mark.parametrize("field", ["recipe", "runtime", "models", "scripts"])
def test_preparation_commands_reject_invalid_mounts_before_execution(
    target: PreparationTarget,
    field: str,
) -> None:
    invalid = replace(
        target,
        recipe=Path("/unsafe,path") if field == "recipe" else target.recipe,
        runtime=Path("/unsafe,path") if field == "runtime" else target.runtime,
        models=Path("/unsafe,path") if field == "models" else target.models,
        scripts=Path("/unsafe,path") if field == "scripts" else target.scripts,
    )

    with pytest.raises(ValueError, match="comma"):
        strata_command(invalid, uid=1000, gid=1000)


def test_comfyui_command_uses_explicit_recipe_and_private_interpreter(
    target: PreparationTarget,
) -> None:
    command = comfyui_command(target, workflow="flux-test", interpreter="/private/bin/python")

    assert command == [
        "/private/bin/python",
        str(target.scripts / "prepare_comfyui_models.py"),
        "--recipe",
        str(target.recipe),
        "--models",
        str(target.models),
        "flux-test",
    ]
    assert not target.models.exists()


def test_comfyui_command_passes_only_approved_download_paths(target: PreparationTarget) -> None:
    reviewed = "models/source-id/model.safetensors"

    approved_digest = "a" * 64

    command = comfyui_command(
        target,
        smoke=True,
        data_descriptor=31,
        approved_files=(reviewed,),
        lock_sha256=approved_digest,
    )

    assert command[-7:] == [
        "--data-guard-fd",
        "31",
        "--smoke",
        "--lock-sha256",
        approved_digest,
        "--approved-files",
        reviewed,
    ]


def test_comfyui_command_requires_explicit_asset_selection(target: PreparationTarget) -> None:
    with pytest.raises(ValueError, match="Select"):
        comfyui_command(target)

    with pytest.raises(ValueError, match="Select"):
        comfyui_command(target, workflow="flux-test", smoke=True)


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("adapter", ["tabbyapi", "strata"])
def test_prepare_direct_uses_shared_planner_when_data_root_is_available(
    tmp_path: Path,
    adapter: str,
    busy: bool,
) -> None:
    import os
    import subprocess
    import sys
    from contextlib import nullcontext

    from launcher import discover_recipes
    from lifecycle_locks import data_guard

    root = Path(__file__).resolve().parents[1]
    recipe = next(
        item
        for item in discover_recipes(root / "recipes", local=False).values()
        if item.adapter == adapter
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    sudo = binaries / "sudo"
    sudo.write_text(
        '#!/bin/sh\nset -eu\ncase "$*" in\n'
        '  "docker context inspect "*) printf "unix:///tmp/engine.sock\\n";;\n'
        '  "docker --host unix:///tmp/engine.sock info "*) printf "local-engine\\n";;\n'
        '  "docker --host unix:///tmp/engine.sock create "*) printf "%s\\n" "$@" >&2; '
        f'printf "%s\\n" {"c" * 64};;\n'
        '  "docker --host unix:///tmp/engine.sock container "*) exit 0;;\n'
        "  *) exit 99;;\nesac\n"
    )
    sudo.chmod(0o755)
    models = tmp_path / "model data"
    image = "sha256:" + "b" * 64
    environment = {**os.environ, "PATH": str(binaries), "LLM_RECIPES_RUNTIME_IMAGE": image}
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    command = [
        sys.executable,
        str(recipe.runtime_source / "scripts/prepare_models.py"),
        "--recipe",
        str(recipe.directory),
        "--models",
        str(models),
    ]
    if adapter == "tabbyapi":
        command += ["--host", "download", "--no-draft", "--approved-files"]
    else:
        command += ["--runtime-image", image]

    guard = data_guard(models, exclusive=True) if busy else nullcontext()
    with guard:
        result = subprocess.run(
            command,
            check=False,
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
        )

    if busy:
        assert result.returncode == (2 if adapter == "tabbyapi" else 1)
        assert "Operation is busy" in result.stderr
        assert not result.stdout
        assert not (models / ".cache").exists()
        return

    assert result.returncode == 0, result.stderr
    assert image in result.stderr.splitlines()
    assert f"type=bind,src={models},dst=/models,readonly" in result.stderr.splitlines()
    assert models.is_dir()


@pytest.mark.parametrize("operation_id", ["../escape", "bad,job", "--option"])
def test_container_plans_reject_invalid_execution_identity(
    target: PreparationTarget,
    operation_id: str,
) -> None:
    with pytest.raises(ValueError, match="instance"):
        strata_command(target, uid=1000, gid=1000, operation_id=operation_id)


def test_exl3_command_rejects_conflicting_stage_options(target: PreparationTarget) -> None:
    with pytest.raises(ValueError, match="conversion"):
        exl3_command(target, "quantize-draft", uid=1000, gid=1000, use_draft=False)

    with pytest.raises(ValueError, match="upgrade-local"):
        exl3_command(target, "download", uid=1000, gid=1000, allow_copy=True)

    with pytest.raises(ValueError, match="donor"):
        exl3_command(target, "upgrade-local", uid=1000, gid=1000, donor="../unsafe")


def test_upgrade_preparation_forwards_private_interpreter_and_immutable_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    import upgrade_runtime
    from doctor import Finding
    from launcher import discover_recipes

    root = Path(__file__).resolve().parents[1]
    selected = next(
        item
        for item in discover_recipes(root / "recipes", local=False).values()
        if item.adapter == "tabbyapi"
    )
    recipe = replace(selected, draft="off")
    commands: list[list[str]] = []
    environment: dict[str, str] = {}

    def run(
        command: list[str], *, check: bool, cwd: Path | None, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        environment.update(env)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        upgrade_runtime, "check_prepared", lambda *a: Finding("Models", "PASS", "Verified")
    )
    image = "sha256:" + "c" * 64

    upgrade_runtime.prepare_models(recipe, tmp_path, "base", image, allow_copy=False, verify=False)

    assert environment["LLM_RECIPES_PYTHON"] == sys.executable
    assert environment["LLM_RECIPES_RUNTIME_IMAGE"] == image
    assert commands[0][:4] == [
        "bash",
        str(recipe.runtime_source / "scripts/prepare-models.sh"),
        str(recipe.directory),
        "upgrade-local",
    ]
    assert commands[0][-1] == "--no-draft"


def test_exl3_command_keeps_restored_bundle_verification_offline_and_read_only(
    target: PreparationTarget,
) -> None:
    command = exl3_command(
        target, "download", uid=1000, gid=1001, approved_files=(), model_lock_sha256="a" * 64
    )

    assert command[-1] == "--approved-files"
    assert "--network=none" in command
    assert f"type=bind,src={target.models},dst=/models,readonly" in command
    assert not any("dst=/models/models" in item for item in command)


def test_exl3_command_refuses_download_without_explicit_approval(target: PreparationTarget) -> None:
    with pytest.raises(ValueError, match="requires approved files"):
        exl3_command(target, "download", uid=1000, gid=1001)


def test_strata_mtp_source_command_mounts_only_approved_cache_parent_writable(
    target: PreparationTarget,
) -> None:
    cache = target.models / ".cache/strata/mtp/owner/model"
    command = strata_mtp_source_command(
        target,
        uid=1000,
        gid=1000,
        cache_parent=cache,
        model_lock_sha256="a" * 64,
        strata_source_sha256="b" * 64,
        operation_id="candidate-mtp",
        noninteractive=False,
    )

    assert "--pull=never" in command
    assert "--network=none" not in command
    assert target.image in command
    assert [
        arg for arg in command if arg.startswith("type=bind,") and not arg.endswith(",readonly")
    ] == [f"type=bind,src={cache},dst=/models/.cache/strata/mtp/owner/model"]
    assert command[command.index(target.image) + 1 :][:3] == [
        "python3",
        "-Es",
        "/runtime/scripts/prepare_models.py",
    ]
    assert command[-4:] == ["--model-lock-sha256", "a" * 64, "--fetch-mtp-source", "b" * 64]
    assert not target.models.exists()
