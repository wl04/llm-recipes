"""Observe host paths mounted by Docker containers, including stopped containers."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import batched
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from docker_endpoint import DockerEngine
from serving_engines import engine_observations


@dataclass(frozen=True)
class ContainerBinding:
    container: str
    state: str
    source: Path
    destination: str
    writable: bool
    managed_recipe: str | None = None
    canonical_bind: bool = False


def _container_ids(docker: Callable[..., str]) -> tuple[str, ...]:
    identifiers = docker("container", "ls", "--all", "--quiet", "--no-trunc").split()
    if any(not re.fullmatch(r"[a-f0-9]{64}", identifier) for identifier in identifiers):
        raise ValueError("Incomplete Docker container identities")
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("Duplicate Docker container identities")
    return tuple(sorted(identifiers))


def _host_path(value: object) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
        raise ValueError("Docker mount has no absolute host source")
    return Path(value)


def _volume_sources(mount: dict[str, Any], docker: Callable[..., str]) -> tuple[Path, ...]:
    name = mount.get("Name")
    source = _host_path(mount.get("Source"))
    driver = mount.get("Driver")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ValueError("Cannot identify Docker volume mount")
    try:
        (volume,) = json.loads(docker("volume", "inspect", name))
        if volume["Name"] != name or volume["Driver"] != driver or driver != "local":
            raise ValueError("Unsupported Docker volume mount driver")
        options = volume["Options"]
        mountpoint = _host_path(volume["Mountpoint"])
    except (KeyError, TypeError) as error:
        raise ValueError("Incomplete Docker volume mount evidence") from error
    if source != mountpoint:
        raise ValueError("Docker volume mount source disagrees with container inspection")
    if options is None or options == {}:
        return (mountpoint,)

    if not isinstance(options, dict) or set(options) - {"device", "type", "o"}:
        raise ValueError("Unsupported Docker volume mount configuration")
    flags = options.get("o")
    if options.get("type") != "none" or not isinstance(flags, str):
        raise ValueError("Unsupported Docker volume mount configuration")
    if not set(flags.split(",")) & {"bind", "rbind"}:
        raise ValueError("Unsupported Docker volume mount configuration")
    return (mountpoint, _host_path(options.get("device")))


def _sources(mount: dict[str, Any], docker: Callable[..., str]) -> tuple[Path, ...]:
    kind = mount.get("Type")
    if kind == "tmpfs" and mount.get("Source") == "":
        return ()
    if kind == "bind":
        return (_host_path(mount.get("Source")),)
    if kind == "volume":
        return _volume_sources(mount, docker)
    raise ValueError(f"Unsupported Docker mount type: {kind}")


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _managed_recipe(container: dict[str, Any]) -> str | None:
    config = container.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if not isinstance(labels, dict) or labels.get("io.llm-recipes.managed") != "true":
        return None
    recipe = labels.get("io.llm-recipes.recipe")
    return recipe if isinstance(recipe, str) and recipe else None


def _container_bindings(
    container: dict[str, Any],
    scopes: tuple[Path, ...],
    docker: Callable[..., str],
    resolve_source: Callable[[Path], Path],
) -> Iterable[ContainerBinding]:
    state = container["State"]["Status"]
    if state not in {"created", "exited", "paused", "restarting", "running", "dead", "removing"}:
        raise ValueError("Unrecognized Docker container state")
    mounts = container["Mounts"]
    if mounts is None:
        return
    if not isinstance(mounts, list):
        raise ValueError("Incomplete Docker mount inventory")
    managed_recipe = _managed_recipe(container)
    for mount in mounts:
        destination, writable = mount["Destination"], mount["RW"]
        if not isinstance(destination, str) or not PurePosixPath(destination).is_absolute():
            raise ValueError("Docker mount has no absolute container destination")
        if not isinstance(writable, bool):
            raise ValueError("Docker mount has no access mode")
        for raw in _sources(mount, docker):
            canonical = resolve_source(raw)
            if any(_overlap(source, scope) for source in (canonical, raw) for scope in scopes):
                yield ContainerBinding(
                    container["Id"],
                    state,
                    canonical,
                    destination,
                    writable,
                    managed_recipe,
                    canonical_bind=mount["Type"] == "bind" and canonical == raw,
                )


class MountObserver(Protocol):
    def observe(self, *arguments: str) -> str: ...
    def identity(self) -> str: ...
    def resolve_mount_source(self, path: Path) -> Path: ...


def inspect_overlapping_bindings(
    paths: Iterable[Path],
    *,
    engine: MountObserver | None = None,
    expected_daemon: str | None = None,
) -> tuple[ContainerBinding, ...]:
    """Refuse incomplete observations; callers hold writer guards across inspection and mutation."""
    scopes = tuple(paths)
    if not scopes:
        return ()
    try:
        engine = engine if engine is not None else DockerEngine.current(interactive=False)
        daemon = engine.identity()
        if expected_daemon is not None and daemon != expected_daemon:
            raise ValueError(f"Cannot confirm Docker daemon {expected_daemon} for mount inspection")
        for scope in scopes:
            if engine.resolve_mount_source(scope) != scope:
                raise ValueError(f"Redirected Docker inspection scope: {scope}")
        bindings = _inspect(scopes, engine)
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed during mount inspection")
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip()
        raise ValueError(detail or "Cannot inspect Docker mount state") from error
    return bindings


def inspect_recorded_bindings(
    paths: Iterable[Path], *, prefix: Path, current: DockerEngine
) -> tuple[ContainerBinding, ...]:
    """Check mounts on every recorded serving daemon while holding the writer guards."""
    scopes = tuple(paths)
    if not scopes:
        return ()
    try:
        observations = engine_observations(prefix, current)
        bindings = tuple(
            binding
            for engine, daemon in observations
            for binding in inspect_overlapping_bindings(
                scopes, engine=engine, expected_daemon=daemon
            )
        )
        if observations != engine_observations(prefix, current):
            raise ValueError("Docker serving daemon observations changed during mount inspection")
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip()
        raise ValueError(detail or "Cannot inspect all recorded serving daemons") from error
    return bindings


def _inspect(scopes: tuple[Path, ...], engine: MountObserver) -> tuple[ContainerBinding, ...]:
    identifiers = _container_ids(engine.observe)
    bindings: set[ContainerBinding] = set()
    for batch in batched(identifiers, 32, strict=False):
        try:
            containers = json.loads(engine.observe("container", "inspect", *batch))
            if sorted(container["Id"] for container in containers) != list(batch):
                raise ValueError("Docker container inspection identities changed")
            for container in containers:
                bindings.update(
                    _container_bindings(
                        container, scopes, engine.observe, engine.resolve_mount_source
                    )
                )
        except (TypeError, KeyError, AttributeError) as error:
            raise ValueError("Incomplete Docker mount evidence") from error
    if _container_ids(engine.observe) != identifiers:
        raise ValueError("Docker container set changed during mount inspection")
    return tuple(sorted(bindings, key=lambda item: (item.container, item.source, item.destination)))
