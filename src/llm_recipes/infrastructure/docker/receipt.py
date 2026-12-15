"""Validate Docker inspection evidence before handing a container to the worker."""

import json
import re
from dataclasses import dataclass, replace

from llm_recipes.application.contracts import GPU, InstanceKey
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import decode, document
from llm_recipes.infrastructure.docker.policy import (
    ENVIRONMENT,
    LABEL,
    SCRATCH,
    Engine,
    Launch,
    Mount,
)


@dataclass(frozen=True, slots=True)
class Container:
    instance: InstanceKey
    image: str
    status: str
    running: bool
    exit_code: int | None = None


@dataclass(frozen=True, slots=True)
class Creation:
    engine: Engine
    launch: Launch
    container: str

    @classmethod
    def restore(cls, engine: str, launch: str, operation: str, container: str) -> Creation:
        if not re.fullmatch("[a-f0-9]{64}", container):
            raise Problem(Reason.INVALID, "Expected a full container ID")
        scope, command = restore_launch(engine, launch, operation)
        return cls(scope, command, container)

    @property
    def instance(self) -> InstanceKey:
        return InstanceKey(self.engine.endpoint, self.engine.daemon, self.container)

    @property
    def claim(self) -> str:
        return f"docker:{self.engine.daemon}:{self.container}"


def restore_launch(engine: str, launch: str, operation: str) -> tuple[Engine, Launch]:
    """Restore only canonical, approved commands. The operation label comes from durable intent."""
    document(launch.encode())
    document(engine.encode())
    try:
        raw = json.loads(launch)
        scope = Engine(**json.loads(engine))
        raw["command"] = tuple(raw["command"])
        raw["mounts"] = tuple(Mount(**item) for item in raw["mounts"])
        if raw["gpu"] is not None:
            hardware = raw["gpu"]
            hardware["groups"] = tuple(hardware["groups"])
            raw["gpu"] = GPU(**hardware)
        command = Launch(**raw)
        if (
            scope.route not in ("direct", "cached")
            or command.operation not in ("0" * 32, operation)
            or dict(command.step(scope).inputs) != {"engine": engine, "launch": launch}
        ):
            raise Problem(Reason.CHANGED, "Launch approval changed")
        bound = replace(command, operation=operation)
        bound.step(scope)
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise Problem(Reason.INVALID, "Invalid launch record") from error
    return scope, bound


def _require(matches: bool) -> None:
    if not matches:
        raise Problem(Reason.CHANGED, "Container does not match the reviewed launch")


def parse(engine: Engine, identity: str, output: str, launch: Launch | None) -> Container:
    try:
        rows = decode(output.encode())
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError
        item = rows[0]
        _require(item["Id"] == identity)
        image = item["Image"]
        state = item["State"]
        running = state["Running"]
        status = state["Status"]
        exit_code = state.get("ExitCode")
        if exit_code is not None and type(exit_code) is not int:
            raise ValueError
        if (
            not re.fullmatch("sha256:[a-f0-9]{64}", image)
            or type(running) is not bool
            or status
            not in ("created", "running", "paused", "restarting", "exited", "removing", "dead")
        ):
            raise ValueError
        if launch:
            _require(image == launch.image)
            config = item["Config"]
            _require(config["Labels"][LABEL] == launch.operation)
            _require(config["User"] == f"{launch.uid}:{launch.gid}")
            _require(config["Entrypoint"] == [launch.command[0]])
            _require((config["Cmd"] or []) == list(launch.command[1:]))
            for expected in ENVIRONMENT:
                key = expected.split("=")[0] + "="
                _require([v for v in config["Env"] if v.startswith(key)] == [expected])
            mounts = item["Mounts"]
            _require(len(mounts) == len(launch.mounts))
            for mount in launch.mounts:
                _require(
                    any(
                        m["Type"] == "bind"
                        and m["Source"] == mount.source
                        and m["Destination"] == mount.target
                        and m["RW"] is mount.writable
                        for m in mounts
                    )
                )
            host = item["HostConfig"]
            _require(host["ReadonlyRootfs"] is True and host["Privileged"] is False)
            _require(host["CapDrop"] == ["ALL"] and not host.get("CapAdd"))
            _require(host["SecurityOpt"] == ["no-new-privileges"])
            if launch.file_view:
                _require(host.get("Tmpfs") == {"/tmp": SCRATCH.split(":", 1)[1]})
                _require([v for v in config["Env"] if v.startswith("HOME=")] == ["HOME=/tmp"])
            _require((host["GroupAdd"] or []) == list(launch.groups))
            _require(not host.get("DeviceRequests") and not host.get("DeviceCgroupRules"))
            _require(
                (host["Devices"] or [])
                == [
                    {"PathOnHost": path, "PathInContainer": path, "CgroupPermissions": "rw"}
                    for path in launch.devices
                ]
            )
            serving = launch.kind == "serve"
            _require(host["NetworkMode"] == ("bridge" if serving else "none"))
            bindings = (
                {
                    f"{launch.container_port}/tcp": [
                        {"HostIp": "127.0.0.1", "HostPort": str(launch.host_port)}
                    ]
                }
                if serving
                else {}
            )
            _require(not host.get("PublishAllPorts") and (host["PortBindings"] or {}) == bindings)
            if running:
                ports = item["NetworkSettings"]["Ports"] or {}
                _require({p: v for p, v in ports.items() if v} == bindings)
    except (Problem, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        if isinstance(error, Problem) and error.reason != Reason.INVALID:
            raise
        raise Problem(Reason.FAILED, "Invalid Docker inspection evidence") from error
    return Container(
        InstanceKey(engine.endpoint, engine.daemon, identity), image, status, running, exit_code
    )
