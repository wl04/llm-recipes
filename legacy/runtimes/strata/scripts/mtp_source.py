"""Share verified BF16 draft tensors across Strata preparations."""

import ast
import fcntl
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path


def tensor_hashes(fetch_script: Path) -> dict[str, str]:
    """Read the expected tensor names and hashes from the pinned engine."""
    for node in ast.parse(fetch_script.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SHA256" for target in node.targets
        ):
            hashes = ast.literal_eval(node.value)
            if (
                isinstance(hashes, dict)
                and hashes
                and all(
                    isinstance(name, str)
                    and re.fullmatch(r"[\w.-]+", name)
                    and isinstance(digest, str)
                    and re.fullmatch("[0-9a-f]{64}", digest)
                    for name, digest in hashes.items()
                )
            ):
                return hashes
    raise ValueError(f"No complete tensor SHA-256 table in {fetch_script}")


def validate(source: Path, url: str, hashes: dict[str, str]) -> None:
    from strata_mtp_pin import validate_tensor_source

    validate_tensor_source(source, url, hashes)


def cache_path(models: Path, repository: str, revision: str) -> Path:
    if (
        not re.fullmatch(r"[\w.-]+/[\w.-]+", repository)
        or any(part in (".", "..") for part in repository.split("/"))
        or not re.fullmatch("[a-f0-9]{40}", revision)
    ):
        raise ValueError("Expected a Hugging Face repository and a pinned MTP commit")
    return models / ".cache/strata/mtp" / repository / revision


def shared_source(
    models: Path,
    repository: str,
    revision: str,
    hashes: dict[str, str],
    fetch: Callable[[Path], None],
    *,
    stage_pin: str | None = None,
) -> Path:
    from atomic_rename import rename_without_replacement
    from model_artifacts import artifact_path
    from paths import create_managed_directory

    ready = artifact_path(
        models, cache_path(models, repository, revision).relative_to(models).as_posix()
    )
    parent = ready.parent
    url = f"https://huggingface.co/{repository}/resolve/{revision}/"
    create_managed_directory(parent)
    directory = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock = os.open(
            f"{revision}.lock",
            os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        try:
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise ValueError(f"Invalid MTP writer guard: {parent}")
            fcntl.flock(lock, fcntl.LOCK_EX)
            if ready.exists():
                validate(ready, url, hashes)
                print(f"Reusing verified MTP source: {ready}", flush=True)
                return ready
            if stage_pin is not None and not re.fullmatch(r"[a-f0-9]{64}", stage_pin):
                raise ValueError("Invalid MTP source staging pin")
            stage_key = f"{revision}.{stage_pin}" if stage_pin is not None else revision
            partial = artifact_path(parent, f"{stage_key}.partial")
            if partial.exists():
                _require_safe_stage(partial)
            marker = None
            if stage_pin is not None:
                marker = artifact_path(parent, f".{stage_key}.owner")
                if marker.exists():
                    info = marker.lstat()
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_size != len(stage_pin)
                        or marker.read_text() != stage_pin
                    ):
                        raise ValueError(f"Conflicting MTP source staging directory: {partial}")
                elif partial.exists():
                    raise ValueError(f"Unowned MTP source staging directory: {partial}")
                else:
                    with marker.open("x") as marker_file:
                        marker_file.write(stage_pin)
                        marker_file.flush()
                        os.fsync(marker_file.fileno())
                    os.fsync(directory)
            print(f"Fetching MTP source into {partial}", flush=True)
            fetch(partial)
            validate(partial, url, hashes)
            rename_without_replacement(directory, partial.name, ready.name)
            if marker is not None:
                marker.unlink()
            os.fsync(directory)
            return ready
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def _require_safe_stage(stage: Path) -> None:
    if not stage.is_dir():
        raise ValueError(f"Invalid MTP staging directory: {stage}")
    for folder, directories, files in os.walk(stage, followlinks=False):
        for name in directories + files:
            path = Path(folder) / name
            info = path.lstat()
            if not (
                stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            ):
                raise ValueError(f"Unsafe MTP staging path: {path}")
