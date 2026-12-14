"""Run a model-free probe on the daemon connection that verified its image."""

from __future__ import annotations

import re
from pathlib import Path

from docker_endpoint import DockerEngine
from pinned_docker import BoundDocker, approved_docker, docker_object
from radiance_gpu import radiance_device
from serving_engines import CREATION_LABEL, pending_device_probe


def _probe_config(family: str, image_id: str, groups: list[int], user: str) -> dict[str, object]:
    devices = ["/dev/kfd", "/dev/dri"]
    host: dict[str, object] = {"NetworkMode": "none"}
    config: dict[str, object] = {"Image": image_id, "HostConfig": host}
    if family == "radiance":
        device = radiance_device()
        devices[1] = str(device.render)
        groups = list(device.groups)
        host["Init"] = True
        config["User"] = user
        config["Env"] = [f"ROCR_VISIBLE_DEVICES={device.uuid}"]
    host["GroupAdd"] = [str(group) for group in sorted(set(groups))]
    host["Devices"] = [
        {"PathOnHost": path, "PathInContainer": path, "CgroupPermissions": "rwm"}
        for path in devices
    ]
    return config


def run_device_probe(
    docker: BoundDocker,
    engine: DockerEngine,
    daemon: str,
    prefix: Path,
    *,
    family: str,
    image_id: str,
    groups: list[int],
    user: str,
) -> int:
    """Keep a probe marker until removal proves that the container cannot run again."""
    config = _probe_config(family, image_id, groups, user)
    interruption: ValueError | KeyboardInterrupt | None = None
    code = 1
    with pending_device_probe(prefix, engine, daemon) as operation:
        config["Labels"] = {CREATION_LABEL: operation}
        created = docker_object(
            docker.require(
                "POST",
                f"/containers/create?name=llm-recipes-device-check-{operation}",
                201,
                payload=config,
            )
        )
        identity = created.get("Id")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise ValueError("Docker did not return a full probe container ID")
        path = f"/containers/{identity}"
        inspected = docker_object(docker.require("GET", f"{path}/json", 200))
        inspected_config = inspected.get("Config")
        labels = inspected_config.get("Labels") if isinstance(inspected_config, dict) else None
        if (
            inspected.get("Id") != identity
            or inspected.get("Image") != image_id
            or not isinstance(labels, dict)
            or labels.get(CREATION_LABEL) != operation
        ):
            raise ValueError("Cannot verify the created device probe")
        try:
            docker.require("POST", f"{path}/start", 204)
            waited = docker_object(
                docker.require("POST", f"{path}/wait?condition=not-running", 200, timeout=65)
            )
            status = waited.get("StatusCode")
            if type(status) is not int or waited.get("Error") is not None:
                raise ValueError("Docker did not confirm the probe exit status")
            code = status
            docker.require("DELETE", f"{path}?v=1", 204)
        except (ValueError, KeyboardInterrupt) as error:
            interruption = error
            _remove_interrupted_probe(engine, daemon, path, identity)
    if interruption is not None:
        raise interruption
    return code


def _remove_interrupted_probe(engine: DockerEngine, daemon: str, path: str, identity: str) -> None:
    try:
        with approved_docker(engine, daemon) as docker:
            docker.require("DELETE", f"{path}?force=1&v=1", 204)
    except ValueError as error:
        raise ValueError(f"Image probe cleanup failed; inspect container {identity}") from error
