"""Retain the local Docker endpoints used for managed serving."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from docker_endpoint import DockerEngine
from lifecycle_locks import file_guard

_REGISTRY = "serving-engines"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_RECORD_BYTES = 4096
CREATION_LABEL = "io.llm-recipes.serve-creation"
_CREATION_RECORD = re.compile(r"[a-f0-9]{64}\.([a-f0-9]{32})\.(creating|probing)")


@dataclass(frozen=True)
class ServingCreation:
    endpoint: str
    daemon: str
    operation: str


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


def _read_bytes(directory: int, name: str) -> bytes:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as record:
        if not stat.S_ISREG(os.fstat(record.fileno()).st_mode):
            raise ValueError("Serving engine record is not a file")
        return record.read(_MAX_RECORD_BYTES + 1)


def _read_strings(content: bytes, count: int) -> tuple[str, ...]:
    try:
        value = json.loads(content) if len(content) <= _MAX_RECORD_BYTES else None
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid serving engine record") from error
    if (
        not isinstance(value, list)
        or len(value) != count
        or not all(isinstance(item, str) for item in value)
    ):
        raise ValueError("Invalid serving engine record")
    return tuple(value)


def _read_record(directory: int, name: str) -> tuple[str, str]:
    content = _read_bytes(directory, name)
    endpoint, daemon = _read_strings(content, 2)
    if (name, content) != _record(endpoint, daemon):
        raise ValueError("Serving engine record does not match its identity")
    return endpoint, daemon


@contextmanager
def _engine_registry(prefix: Path, engine: DockerEngine, daemon: str) -> Iterator[tuple[int, str]]:
    name, _ = _record(engine.endpoint, daemon)
    with (
        file_guard(prefix / "locks" / f"serving-{name}.lock", exclusive=True),
        _registry(prefix, create=True) as directory,
    ):
        if directory is None:
            raise ValueError("Cannot create serving engine registry")
        try:
            _, previous = _read_record(directory, name)
        except FileNotFoundError:
            pass
        else:
            if previous != daemon:
                raise ValueError(f"Cannot confirm serving daemon {previous} at {engine.endpoint}")
        yield directory, name


@contextmanager
def _claim_engine(
    prefix: Path, engine: DockerEngine, daemon: str, *, new: bool = True
) -> Iterator[tuple[int, str]]:
    name, content = _record(engine.endpoint, daemon)
    with _engine_registry(prefix, engine, daemon) as (directory, _):
        try:
            _read_record(directory, name)
        except FileNotFoundError:
            if not new:
                raise ValueError(f"Missing serving daemon claim: {engine.endpoint}") from None
            _publish_record(directory, name, content)
        yield directory, name


def remember_serving_engine(prefix: Path, engine: DockerEngine, daemon: str) -> None:
    """Persist the daemon identity without replacing a different earlier claim."""
    with _claim_engine(prefix, engine, daemon):
        pass


@contextmanager
def _pending_container(
    prefix: Path, engine: DockerEngine, daemon: str, *, probe: bool
) -> Iterator[str]:
    claim = _engine_registry if probe else _claim_engine
    with claim(prefix, engine, daemon) as (directory, name):
        operation = uuid4().hex
        suffix = "probing" if probe else "creating"
        intent = f"{Path(name).stem}.{operation}.{suffix}"
        _publish_record(
            directory, intent, json.dumps([engine.endpoint, daemon, operation]).encode()
        )
        yield operation
        try:
            os.unlink(intent, dir_fd=directory)
            os.fsync(directory)
        except OSError as error:
            raise ValueError(f"Cannot retire serving creation record: {intent}: {error}") from error


def pending_serving_create(
    prefix: Path, engine: DockerEngine, daemon: str
) -> AbstractContextManager[str]:
    """Retain a crash marker unless the caller verifies the new container on the claimed daemon."""
    return _pending_container(prefix, engine, daemon, probe=False)


def pending_device_probe(
    prefix: Path, engine: DockerEngine, daemon: str
) -> AbstractContextManager[str]:
    """Retain recovery evidence until the probe is absent, without a permanent serving claim."""
    return _pending_container(prefix, engine, daemon, probe=True)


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
            if name.endswith((".creating", ".probing")):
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


def _read_creation(directory: int, name: str) -> ServingCreation:
    endpoint, daemon, operation = _read_strings(_read_bytes(directory, name), 3)
    claim, _ = _record(endpoint, daemon)
    match = _CREATION_RECORD.fullmatch(name)
    if match is None or match[1] != operation or not name.startswith(Path(claim).stem + "."):
        raise ValueError(f"Serving creation record does not match its identity: {name}")
    return ServingCreation(endpoint, daemon, operation)


def _creation_records(prefix: Path) -> tuple[tuple[str, ServingCreation], ...]:
    with _registry(prefix, create=False) as directory:
        if directory is None:
            return ()
        try:
            pending: list[tuple[str, ServingCreation]] = []
            for name in sorted(os.listdir(directory)):
                if name.endswith((".creating", ".probing")):
                    with suppress(FileNotFoundError):
                        pending.append((name, _read_creation(directory, name)))
            return tuple(pending)
        except OSError as error:
            raise ValueError(f"Cannot read pending serving creations: {error}") from error


def serving_creations(prefix: Path) -> tuple[ServingCreation, ...]:
    """List unresolved creations and probes without contacting Docker."""
    return tuple(record for _, record in _creation_records(prefix))


def verify_created_container(
    engine: DockerEngine, daemon: str, operation: str, identity: str
) -> None:
    """Confirm the creation label and full ID without starting or removing a container."""
    if not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("Docker did not return a full container ID")
    if engine.identity() != daemon:
        raise ValueError("Docker daemon changed before confirming the created container")
    template = '{{.Id}} {{index .Config.Labels "' + CREATION_LABEL + '"}}'
    inspected = engine.observe("container", "inspect", "--format", template, identity)
    if inspected != f"{identity} {operation}" or engine.identity() != daemon:
        raise ValueError("Cannot verify the created container on its Docker daemon")


def reconcile_serving_create(
    prefix: Path, operation: str, *, confirm_not_created: bool = False
) -> str | None:
    """Retire verified creation evidence, or confirm absence after a known failed request."""
    if not re.fullmatch(r"[a-f0-9]{32}", operation):
        raise ValueError("Invalid serving creation ID")
    matching = [
        (name, item) for name, item in _creation_records(prefix) if item.operation == operation
    ]
    if len(matching) != 1:
        raise ValueError(f"Serving creation is missing or ambiguous: {operation}")
    ((name, creation),) = matching
    probe = name.endswith(".probing")
    engine = DockerEngine(creation.endpoint, interactive=False)
    registry = (
        _engine_registry(prefix, engine, creation.daemon)
        if probe
        else _claim_engine(prefix, engine, creation.daemon, new=False)
    )
    with registry as (directory, _):
        if _read_creation(directory, name) != creation:
            raise ValueError(f"Serving creation record changed: {operation}")
        if engine.identity() != creation.daemon:
            raise ValueError(
                f"Cannot confirm serving daemon {creation.daemon} at {engine.endpoint}"
            )
        identities = engine.observe(
            "container",
            "ls",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={CREATION_LABEL}={operation}",
        ).split()
        if probe and not confirm_not_created:
            raise ValueError("Confirm the device probe is absent before retiring its record")
        if confirm_not_created:
            if identities:
                raise ValueError(
                    f"Docker found a matching container for {operation}; record retained"
                )
            if engine.identity() != creation.daemon:
                raise ValueError(
                    f"Cannot confirm serving daemon {creation.daemon} at {engine.endpoint}"
                )
            identity = None
        else:
            if len(identities) != 1:
                raise ValueError(
                    f"Cannot establish what Docker created for {operation}; record retained"
                )
            (identity,) = identities
            verify_created_container(engine, creation.daemon, operation, identity)
        if _read_creation(directory, name) != creation:
            raise ValueError(f"Serving creation record changed: {operation}")
        try:
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
        except OSError as error:
            raise ValueError(
                f"Cannot retire serving creation record {operation}: {error}"
            ) from error
    return identity
