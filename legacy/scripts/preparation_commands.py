"""Pure preparation argv builders for an already resolved recipe selection."""

import re
import sys
from dataclasses import dataclass
from pathlib import Path

from exl3_artifacts import writable_paths as exl3_writable_paths
from launcher import gpu_access_args, image_reference, instance_name, mount


@dataclass(frozen=True)
class PreparationTarget:
    """Explicit bind sources and image; command planning never rediscovers a selection."""

    recipe: Path
    runtime: Path
    models: Path
    scripts: Path
    image: str
    runtime_pin: str | None = None


def _mounts(target: PreparationTarget, *, readonly: bool = False) -> list[str]:
    arguments: list[str] = []
    for source, destination, read_only in (
        (target.recipe, f"/recipes/{target.recipe.name}", True),
        (target.runtime, "/runtime", True),
        (target.models, "/models", readonly),
        (target.scripts, "/repo-scripts", True),
    ):
        if not source.is_absolute():
            raise ValueError(f"Preparation paths must be absolute: {source}")
        arguments += mount(source, destination, readonly=read_only)
    instance_name(target.recipe.name)
    return arguments


def _container(
    target: PreparationTarget,
    *,
    uid: int,
    gid: int,
    operation_id: str | None,
    noninteractive: bool,
    offline: bool,
) -> list[str]:
    image_reference(target.image)
    if uid < 0 or gid < 0:
        raise ValueError("Preparation user and group IDs must be nonnegative")
    command = ["sudo", *(["-n"] if noninteractive else []), "docker", "run", "--rm"]
    if operation_id is not None:
        operation_id = instance_name(operation_id)
        command += [
            "--name",
            f"llm-recipes-prepare-{operation_id}",
            "--label",
            f"io.llm-recipes.operation={operation_id}",
            "--label",
            f"io.llm-recipes.recipe={instance_name(target.recipe.name)}",
        ]
    if offline:
        command.append("--network=none")
    if offline or (operation_id is not None and noninteractive):
        command.append("--pull=never")
    return [*command, "--init", "--user", f"{uid}:{gid}", "--env", "PYTHONUNBUFFERED=1"]


def _donor(value: str) -> str:
    if value != "base" and not re.fullmatch(r"v[0-9][A-Za-z0-9.-]{0,126}", value):
        raise ValueError("Invalid preparation donor key")
    return value


def exl3_command(
    target: PreparationTarget,
    action: str,
    *,
    uid: int,
    gid: int,
    groups: list[int] | None = None,
    use_draft: bool = True,
    donor: str = "base",
    allow_copy: bool = False,
    verify: bool = False,
    operation_id: str | None = None,
    noninteractive: bool = False,
    approved_files: tuple[str, ...] | None = None,
    model_lock_sha256: str | None = None,
) -> list[str]:
    """Plan target downloads, draft conversion, or an offline local upgrade."""
    if action not in {"download", "quantize-draft", "upgrade-local"}:
        raise ValueError("Invalid EXL3 preparation action")
    if action == "quantize-draft" and not use_draft:
        raise ValueError("Draft conversion cannot be disabled for quantize-draft")
    if action != "upgrade-local" and (donor != "base" or allow_copy or verify):
        raise ValueError("Donor, copy and verification options require upgrade-local")
    if action == "download" and approved_files is None:
        raise ValueError("EXL3 download requires approved files")
    if action == "download" and not re.fullmatch(r"[0-9a-f]{64}", model_lock_sha256 or ""):
        raise ValueError("EXL3 download requires an approved model-lock checksum")
    if action != "download" and (approved_files is not None or model_lock_sha256 is not None):
        raise ValueError("Approved files and model-lock checksum require download preparation")
    write_sources = action == "download" and bool(approved_files)
    mounts = _mounts(target, readonly=True)
    recipe_data = Path("recipes") / instance_name(target.recipe.name)
    for path in exl3_writable_paths(recipe_data, write_sources=write_sources):
        mounts += mount(target.models / path, f"/models/{path}")
    local = action == "upgrade-local"
    offline = not write_sources
    command = _container(
        target,
        uid=uid,
        gid=gid,
        operation_id=operation_id,
        noninteractive=noninteractive,
        offline=offline,
    )
    if action == "quantize-draft" or (local and use_draft):
        command += gpu_access_args(groups or [])
    for setting in (
        "HF_HOME=/models/.cache/huggingface",
        "XDG_CACHE_HOME=/models/.cache",
        "TRITON_CACHE_DIR=/models/.cache/triton",
    ):
        command += ["--env", setting]
    if offline:
        command += ["--env", "HF_HUB_OFFLINE=1"]
    command += [
        *mounts,
        target.image,
        "python3",
        "/runtime/scripts/prepare_models.py",
        "--recipe",
        f"/recipes/{target.recipe.name}",
        *(["--runtime-pin", target.runtime_pin] if target.runtime_pin is not None else []),
        action,
    ]
    if approved_files is not None and model_lock_sha256 is not None:
        command += ["--model-lock-sha256", model_lock_sha256, "--approved-files", *approved_files]
    if local:
        command += ["--donor", _donor(donor)]
    if allow_copy:
        command.append("--allow-copy")
    if verify:
        command.append("--verify")
    if not use_draft:
        command.append("--no-draft")
    return command


def strata_command(
    target: PreparationTarget,
    *,
    uid: int,
    gid: int,
    local_only: bool = False,
    use_draft: bool = True,
    use_vision: bool = True,
    approved_downloads: tuple[str, ...] = (),
    model_lock_sha256: str | None = None,
    donor: str = "base",
    allow_copy: bool = False,
    verify: bool = False,
    operation_id: str | None = None,
    noninteractive: bool = False,
) -> list[str]:
    """Plan Strata's CPU-side artifact preparation without probing Docker or devices."""
    if local_only and not (use_draft and use_vision):
        raise ValueError("Local upgrade preparation requires the full artifact set")
    if local_only and approved_downloads:
        raise ValueError("Local upgrade preparation cannot approve downloads")
    offline = local_only or approved_downloads == ()
    mounts = _mounts(target, readonly=True)
    command = _container(
        target,
        uid=uid,
        gid=gid,
        operation_id=operation_id,
        noninteractive=noninteractive,
        offline=offline,
    )
    command += ["--env", "HOME=/tmp", "--env", "XDG_CACHE_HOME=/cache", *mounts]
    recipe_data = Path("recipes") / target.recipe.name
    command += mount(target.models / recipe_data, f"/models/{recipe_data.as_posix()}")
    command += mount(target.models / ".cache", "/cache")
    command += mount(target.models / ".cache", "/models/.cache")
    if any(path.startswith("models/") for path in approved_downloads):
        command += mount(target.models / "models", "/models/models")
    mtp_download = any(path.startswith(".cache/strata/mtp/") for path in approved_downloads)
    command += [
        target.image,
        "python3",
        *(["-Es"] if mtp_download else []),
        "/runtime/scripts/prepare_models.py",
        "--recipe",
        f"/recipes/{target.recipe.name}",
        *(["--runtime-pin", target.runtime_pin] if target.runtime_pin is not None else []),
        "--inside-container",
    ]
    if model_lock_sha256 is not None:
        command += ["--model-lock-sha256", model_lock_sha256]
    for path in approved_downloads:
        command += ["--allow-download", path]
    if not use_draft:
        command.append("--no-draft")
    if not use_vision:
        command.append("--no-vision")
    if local_only:
        command += ["--local-only", "--donor", _donor(donor)]
    if allow_copy:
        command.append("--allow-copy")
    if verify:
        command.append("--verify")
    return command


def strata_mtp_source_command(
    target: PreparationTarget,
    *,
    uid: int,
    gid: int,
    cache_parent: Path,
    model_lock_sha256: str,
    strata_source_sha256: str,
    operation_id: str,
    noninteractive: bool,
) -> list[str]:
    """Allow network only in the immutable image's source-only MTP writer."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", target.image):
        raise ValueError("MTP source repair requires an immutable image")
    command = _container(
        target,
        uid=uid,
        gid=gid,
        operation_id=operation_id,
        noninteractive=noninteractive,
        offline=False,
    )
    if "--pull=never" not in command:
        command.append("--pull=never")
    cache_subpath = cache_parent.relative_to(target.models)
    if not cache_subpath.is_relative_to(".cache/strata/mtp"):
        raise ValueError("Invalid MTP source cache mount")
    return [
        *command,
        "--env",
        "HOME=/tmp",
        *_mounts(target, readonly=True),
        *mount(cache_parent, f"/models/{cache_subpath.as_posix()}"),
        target.image,
        "python3",
        "-Es",
        "/runtime/scripts/prepare_models.py",
        "--recipe",
        f"/recipes/{target.recipe.name}",
        "--inside-container",
        "--model-lock-sha256",
        model_lock_sha256,
        "--fetch-mtp-source",
        strata_source_sha256,
    ]


def comfyui_command(
    target: PreparationTarget,
    *,
    workflow: str | None = None,
    smoke: bool = False,
    interpreter: str | None = None,
    data_descriptor: int | None = None,
    approved_files: tuple[str, ...] | None = None,
    lock_sha256: str | None = None,
) -> list[str]:
    """Plan only explicitly selected assets, using the host's private interpreter."""
    if (workflow is None) == (not smoke):
        raise ValueError("Select either a workflow or smoke assets")
    if data_descriptor is not None and (approved_files is None or lock_sha256 is None):
        raise ValueError("Managed asset preparation requires an approved lock digest and files")
    _mounts(target)
    selection = ["--smoke"] if smoke else [instance_name(str(workflow))]
    return [
        interpreter or sys.executable,
        str(target.scripts / "prepare_comfyui_models.py"),
        "--recipe",
        str(target.recipe),
        "--models",
        str(target.models),
        *(["--data-guard-fd", str(data_descriptor)] if data_descriptor is not None else ()),
        *selection,
        *(["--lock-sha256", lock_sha256] if lock_sha256 is not None else ()),
        *(["--approved-files", *approved_files] if approved_files is not None else ()),
    ]
