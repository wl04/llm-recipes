"""Persist ownership before a direct Docker client can launch a data writer."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from docker_endpoint import DockerEngine
from lifecycle_locks import data_guard, require_data_root
from paths import runtime_prefix
from preparation_recovery import require_no_interrupted_jobs, retire_preparation_container


def _directory(models: Path) -> Path:
    path = models / ".lifecycle-writers"
    if path != path.resolve():
        raise ValueError(f"Redirected writer records: {path}")
    return path


def require_no_writer_intents(models: Path) -> None:
    try:
        intents = sorted(
            path
            for path in _directory(models).iterdir()
            if not re.fullmatch(r"\.[a-f0-9]{32}-direct\.tmp", path.name)
        )
    except FileNotFoundError:
        return
    if intents:
        intent = intents[0]
        raise ValueError(f"Direct writer {intent.stem} requires reconciliation: {intent}")


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _record(models: Path, operation: str, recipe: str, daemon: str, endpoint: str) -> Path:
    directory = _directory(models)
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{operation}.intent"
    temporary = directory / f".{operation}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as output:
            output.write(f"{recipe}\n{daemon}\n{endpoint}\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        _sync(directory)
        _sync(models)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _clear(path: Path) -> None:
    path.unlink()
    _sync(path.parent)


def _validate_recipe(recipe: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", recipe):
        raise ValueError("Invalid direct writer recipe")


def _retire(
    engine: DockerEngine, daemon: str, recipe: str, operation: str, *, expected: str | None = None
) -> None:
    if engine.identity() != daemon:
        raise ValueError("Docker daemon does not match the recorded direct writer")
    retire_preparation_container(
        recipe,
        operation=operation,
        expected=expected,
        docker=engine.observe,
    )
    if engine.identity() != daemon:
        raise ValueError("Docker daemon changed during direct writer inspection")


def reconcile_writer(models: Path, operation: str) -> None:
    """Clear a direct writer intent only if the owned container cannot start."""
    if not re.fullmatch(r"[a-f0-9]{32}-direct", operation):
        raise ValueError("Invalid direct writer operation")
    with data_guard(models, exclusive=True):
        path = _directory(models) / f"{operation}.intent"
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"Invalid direct writer record: {path}")
            fields = source.read(4096).splitlines()
        if len(fields) != 3:
            raise ValueError(f"Incomplete direct writer record: {path}")
        recipe, daemon, endpoint = fields
        _validate_recipe(recipe)
        engine = DockerEngine.from_endpoint(endpoint, interactive=False)
        if engine.endpoint != endpoint:
            raise ValueError("Docker socket path changed since direct writer launch")
        try:
            _retire(engine, daemon, recipe, operation)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or "").strip()
            raise ValueError(
                detail or "Cannot inspect or retire the direct Docker writer"
            ) from error
        _clear(path)


def run_direct_writer(models: Path, recipe: str, build: Callable[[str], list[str]]) -> int:
    """Create before attaching, so an abandoned create request cannot launch a writer."""
    _validate_recipe(recipe)
    inherited = os.environ.get("LLM_RECIPES_TRIAL_DATA_GUARD")
    descriptor = None
    root_identity = None
    if inherited is not None:
        descriptor, device, inode = map(int, inherited.split(":"))
        root_identity = device, inode
        require_data_root(models, root_identity)
    with data_guard(models, exclusive=True, inherited=descriptor, expected_identity=root_identity):
        if root_identity is not None:
            require_data_root(models, root_identity)
        require_no_interrupted_jobs(runtime_prefix().expanduser().resolve(), models)
        operation = f"{uuid4().hex}-direct"
        if root_identity is not None:
            require_data_root(models, root_identity)
        command = build(operation)
        noninteractive = command[:2] == ["sudo", "-n"]
        prefix = ["sudo", *(["-n"] if noninteractive else []), "docker", "run", "--rm"]
        if command[: len(prefix)] != prefix:
            raise ValueError("Unexpected direct preparation command")
        try:
            engine = DockerEngine.current(interactive=not noninteractive)
            daemon = engine.identity()
        except subprocess.CalledProcessError as error:
            if error.stderr:
                print(error.stderr, file=sys.stderr, end="")
            return error.returncode
        if root_identity is not None:
            require_data_root(models, root_identity)
        intent = _record(models, operation, recipe, daemon, engine.endpoint)
        try:
            created = subprocess.run(
                engine.argv("create", *command[len(prefix) :]),
                stdout=subprocess.PIPE,
                text=True,
                check=False,
            )
        except OSError:
            _clear(intent)
            raise
        if created.returncode:
            # There is no start request on this path, even if Docker completes creation.
            _clear(intent)
            return created.returncode
        identity = created.stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise ValueError(f"Invalid created container identity: {intent}")
        try:
            if engine.identity() != daemon:
                raise ValueError("Docker daemon changed before direct writer launch")
            result = subprocess.run(
                engine.argv("container", "start", "--attach", identity), check=False
            )
            _retire(engine, daemon, recipe, operation, expected=identity)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else None
            raise ValueError(
                f"{detail or error}; direct writer {operation} requires reconciliation"
            ) from error
        _clear(intent)
        return result.returncode
