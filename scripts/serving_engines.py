"""Retain the local Docker endpoints used for managed serving."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from docker_endpoint import DockerEngine
from lifecycle_locks import file_guard

_REGISTRY = "serving-engines"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_RECORD_BYTES = 4096


def _sync_parents(prefix: Path) -> None:
    # The caller's locks may have created these directories without syncing their links.
    for ancestor in prefix.parents:
        try:
            descriptor = os.open(ancestor, _DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as error:
            raise OSError(f"Cannot sync serving registry ancestor {ancestor}: {error}") from error


@contextmanager
def _registry(prefix: Path, *, create: bool) -> Iterator[int | None]:
    if create:
        prefix.mkdir(parents=True, exist_ok=True)
    try:
        parent = os.open(prefix, _DIRECTORY)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(_REGISTRY, mode=0o700, dir_fd=parent)
            os.fsync(parent)
            _sync_parents(prefix)
        try:
            directory = os.open(_REGISTRY, _DIRECTORY, dir_fd=parent)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        except OSError as error:
            if error.errno not in {errno.ELOOP, errno.ENOTDIR}:
                raise
            raise ValueError(f"Redirected serving engine registry: {prefix / _REGISTRY}") from error
        try:
            yield directory
            live = os.stat(_REGISTRY, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(live, os.fstat(directory)) or not os.path.samestat(
                prefix.lstat(), os.fstat(parent)
            ):
                raise ValueError(f"Serving engine registry changed during access: {prefix}")
        finally:
            os.close(directory)
    finally:
        os.close(parent)


def _record(endpoint: str, daemon: str) -> tuple[str, bytes]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:-]{0,127}", daemon):
        raise ValueError("Invalid serving daemon identity")
    engine = DockerEngine.from_endpoint(endpoint, interactive=False)
    if engine.endpoint != endpoint:
        raise ValueError(f"Redirected serving daemon endpoint: {endpoint}")
    content = json.dumps([endpoint, daemon], separators=(",", ":")).encode()
    if len(content) > _MAX_RECORD_BYTES:
        raise ValueError("Serving daemon endpoint is too long")
    return hashlib.sha256(endpoint.encode()).hexdigest() + ".json", content


def _publish_record(directory: int, name: str, content: bytes) -> None:
    temporary = f".{uuid4().hex}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        with os.fdopen(descriptor, "wb") as record:
            record.write(content)
            record.flush()
            os.fsync(record.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def _read_record(directory: int, name: str) -> tuple[str, str]:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as record:
        if not stat.S_ISREG(os.fstat(record.fileno()).st_mode):
            raise ValueError("Serving engine record is not a file")
        content = record.read(_MAX_RECORD_BYTES + 1)
    try:
        value = json.loads(content) if len(content) <= _MAX_RECORD_BYTES else None
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid serving engine record") from error
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(item, str) for item in value)
    ):
        raise ValueError("Invalid serving engine record")
    endpoint, daemon = value
    if (name, content) != _record(endpoint, daemon):
        raise ValueError("Serving engine record does not match its identity")
    return endpoint, daemon


@contextmanager
def _claim_engine(prefix: Path, engine: DockerEngine, daemon: str) -> Iterator[tuple[int, str]]:
    name, content = _record(engine.endpoint, daemon)
    with (
        file_guard(prefix / "locks" / f"serving-{name}.lock", exclusive=True),
        _registry(prefix, create=True) as directory,
    ):
        if directory is None:
            raise ValueError("Cannot create serving engine registry")
        try:
            _, previous = _read_record(directory, name)
        except FileNotFoundError:
            _publish_record(directory, name, content)
        else:
            if previous != daemon:
                raise ValueError(f"Cannot confirm serving daemon {previous} at {engine.endpoint}")
        yield directory, name


def remember_serving_engine(prefix: Path, engine: DockerEngine, daemon: str) -> None:
    """Persist the daemon identity without replacing a different earlier claim."""
    with _claim_engine(prefix, engine, daemon):
        pass


@contextmanager
def pending_serving_create(prefix: Path, engine: DockerEngine, daemon: str) -> Iterator[str]:
    """Retain a crash marker unless the caller verifies the new container on the claimed daemon."""
    with _claim_engine(prefix, engine, daemon) as (directory, name):
        operation = uuid4().hex
        intent = f"{Path(name).stem}.{operation}.creating"
        _publish_record(
            directory, intent, json.dumps([engine.endpoint, daemon, operation]).encode()
        )
        yield operation
        try:
            os.unlink(intent, dir_fd=directory)
            os.fsync(directory)
        except OSError as error:
            raise ValueError(f"Cannot retire serving creation record: {intent}: {error}") from error


def _saved_engines(prefix: Path) -> dict[DockerEngine, str]:
    saved: dict[DockerEngine, str] = {}
    with _registry(prefix, create=False) as directory:
        if directory is None:
            return saved
        try:
            records = sorted(os.listdir(directory))
        except OSError as error:
            raise ValueError(f"Cannot list serving engine records in {prefix}") from error
        for name in records:
            if re.fullmatch(r"\.[0-9a-f]{32}\.tmp", name):
                continue
            if name.endswith(".creating"):
                raise ValueError(
                    f"Unresolved serving container creation: {prefix / _REGISTRY / name}"
                )
            try:
                endpoint, daemon = _read_record(directory, name)
            except (OSError, ValueError) as error:
                raise ValueError(f"Cannot verify serving engine record {name}: {error}") from error
            saved[DockerEngine(endpoint, interactive=False)] = daemon
    return saved


def engine_observations(
    prefix: Path, current: DockerEngine
) -> tuple[tuple[DockerEngine, str], ...]:
    """Inspect recorded endpoints as well as the active one; missing evidence is not absence."""
    known = _saved_engines(prefix)
    active = DockerEngine(current.endpoint, interactive=False)
    expected = known.pop(active, "")
    pairs = [*known.items(), (current, expected)]
    observations: list[tuple[DockerEngine, str]] = []
    for engine, expected in pairs:
        actual = engine.identity()
        if expected and actual != expected:
            raise ValueError(f"Cannot confirm serving daemon {expected} at {engine.endpoint}")
        observations.append((engine, actual))
    return tuple(sorted(observations, key=lambda result: result[0].endpoint))
