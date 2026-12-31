"""CPU boundaries for the installed workflow. No launcher services are substituted."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from llm_recipes.application.contracts import GPU
from llm_recipes.application.models import ModelFile
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.processes import Result
from tests.adapters.strata.fixture import write_pack

BASE = "sha256:" + "a" * 64
IMAGE = "sha256:" + "b" * 64


@dataclass
class RuntimeHost:
    base: bool = False
    build: str = ""
    bundle: str = ""
    lose_build: bool = False
    effects: list[str] = field(default_factory=list)

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        args = argv[5:]
        assert argv[:2] == ("/usr/bin/docker", "--config")
        assert argv[3:5] == ("--host", "unix:///var/run/docker.sock")
        if args[:4] == ("buildx", "--builder", "default", "history"):
            assert args[4] == "ls"
            return Result(0)
        if args[0] == "build":
            config = Path(argv[2])
            assert config.parent in (Path("/tmp"), Path("/run"))
            assert config.name.startswith("llm-recipes-build-")
        else:
            assert argv[2] == "/proc/self"
        if args[0] == "info":
            return Result(0, "daemon-a 28.1.0")
        if args[:2] == ("image", "inspect"):
            if "@sha256:" in args[-1]:
                if not self.base:
                    return Result(1, err="Error: No such image: missing")
                return Result(0, f"{BASE} linux/amd64")
            assert args[-1] == IMAGE
            if args[-2] == "{{.Id}}":
                return Result(0, IMAGE)
            return Result(0, f"{IMAGE} linux/amd64 {self.bundle} {self.build}")
        if args[:2] == ("image", "pull"):
            assert "@sha256:" in args[-1]
            self.effects.append("pull")
            self.base = True
            return Result(0)
        if args[:2] == ("image", "ls"):
            if "--all" not in args:
                return Result(0)
            return Result(0, IMAGE if self.build and self.build in args[-1] else "")
        if args[0] == "build":
            assert self.base
            assert (Path(args[-1]) / "Dockerfile").is_file()
            assert "--pull=false" in args
            self.effects.append("build")
            labels = dict(a.split("=", 1) for a in args if a.startswith("llm-recipes."))
            self.bundle, self.build = labels["llm-recipes.bundle"], labels["llm-recipes.operation"]
            if self.lose_build:
                raise Problem(Reason.UNAVAILABLE, "Build reply lost")
            return Result(0, IMAGE)
        raise AssertionError(args)


DEVICE = GPU(
    "host", "0000:04:00.0", "0x7550", 42, "gfx1201", 16 << 30, "/dev/dri/renderD130", (44, 109)
)


class Hardware(LinuxHost):
    def gpus(self) -> tuple[GPU, ...]:
        return (DEVICE,)

    def check_port(self, port: int) -> str:
        assert port == 5190
        return "No listener detected"

    def memory(self) -> int:
        return 64 << 30


def _values(args: tuple[str, ...], key: str) -> list[str]:
    return [args[i + 1] for i, flag in enumerate(args) if flag == key]


@dataclass
class Process:
    args: tuple[str, ...]
    id: str
    status: str = "created"
    exit_code: int = 0

    def value(self, key: str) -> str:
        (value,) = _values(self.args, key)
        return value

    @property
    def mounts(self) -> dict[str, Path]:
        sources = {}
        for spec in _values(self.args, "--mount"):
            fields = dict(p.split("=", 1) for p in spec.split(",") if "=" in p)
            sources[fields["dst"]] = Path(fields["src"])
        return sources

    def inspect(self) -> Result:
        args = self.args
        i = args.index("--entrypoint")
        ports = {}
        if "--publish" in args:
            host, port, target = self.value("--publish").split(":")
            ports[target] = [{"HostIp": host, "HostPort": port}]
        item = {
            "Id": self.id,
            "Image": args[i + 2],
            "State": {
                "Status": self.status,
                "Running": self.status == "running",
                "ExitCode": self.exit_code,
            },
            "Config": {
                "Labels": dict(value.split("=", 1) for value in _values(args, "--label")),
                "User": self.value("--user"),
                "Entrypoint": [args[i + 1]],
                "Cmd": args[i + 3 :],
                "Env": _values(args, "--env"),
            },
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(source),
                    "Destination": name,
                    "RW": "readonly" not in spec.split(","),
                }
                for (name, source), spec in zip(
                    self.mounts.items(), _values(args, "--mount"), strict=True
                )
            ],
            "HostConfig": {
                "ReadonlyRootfs": "--read-only" in args,
                "Privileged": "--privileged" in args,
                "Tmpfs": dict(v.split(":", 1) for v in _values(args, "--tmpfs")),
                "CapDrop": ["ALL"] if "--cap-drop=ALL" in args else [],
                "SecurityOpt": [
                    a.removeprefix("--security-opt=")
                    for a in args
                    if a.startswith("--security-opt=")
                ],
                "Devices": [
                    dict(
                        zip(
                            ("PathOnHost", "PathInContainer", "CgroupPermissions"),
                            value.split(":"),
                            strict=True,
                        )
                    )
                    for value in _values(args, "--device")
                ],
                "GroupAdd": _values(args, "--group-add"),
                "PortBindings": ports,
                "NetworkMode": "bridge" if "--network=bridge" in args else "none",
            },
            "NetworkSettings": {"Ports": ports},
        }
        return Result(0, json.dumps([item]))

    def convert(self) -> None:
        assert "--network=none" in self.args
        assert "--device" not in self.args
        files = []
        for name, path in self.mounts.items():
            if not name.startswith("/model/"):
                continue
            content = path.read_bytes()
            files.append(
                ModelFile(
                    Path(name).name, str(path), sha256(content).hexdigest(), len(content), 1, 1
                )
            )
        write_pack(self.mounts["/output"], tuple(files), compat_bf16=self.args[-1] == "bf16")


@dataclass
class External(RuntimeHost):
    processes: dict[str, Process] = field(default_factory=dict)
    lost: str = ""
    after: Callable[[Process], None] | None = None

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        args = argv[5:]
        if args[0] != "container":
            return super().__call__(argv, foreground=foreground)
        action = args[1]
        if action == "ls":
            return Result(
                0,
                "\n".join(
                    p.id
                    for p in self.processes.values()
                    if "--filter" not in args or args[-1].removeprefix("label=") in p.args
                ),
            )
        if action == "create":
            key = f"{len(self.processes) + 1:064x}"
            proc = Process(args, key)
            self.processes[key] = proc
        else:
            proc = self.processes[args[-1]]
        if action == "inspect":
            return proc.inspect()
        if action == "logs":
            return Result(0, "loading\nready\n")
        if action == "start":
            proc.status = "running"
            if "/output" in proc.mounts:
                proc.convert()
                proc.status = "exited"
                if self.after:
                    self.after(proc)
        elif action == "stop":
            proc.status = "exited"
        elif action == "wait":
            if self.lost != "wait":
                return Result(0, str(proc.exit_code))
        elif action != "create":
            raise AssertionError(args)
        self.effects.append(action)
        if self.lost == action:
            raise Problem(Reason.UNAVAILABLE, "Receipt lost")
        return Result(0, proc.id)
