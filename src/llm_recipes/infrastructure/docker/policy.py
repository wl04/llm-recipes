"""Review material and command generation for local conversion and serving."""

import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from llm_recipes.domain.contracts import Problem, Reason, Step, canonical
from llm_recipes.infrastructure.hardware import GPU

type Route = Literal["direct", "cached"]
LABEL = "llm-recipes.operation"
ENVIRONMENT = ("HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1", "HF_HUB_DISABLE_TELEMETRY=1")


@dataclass(frozen=True, slots=True)
class Engine:
    endpoint: str
    daemon: str
    route: Route
    version: str


@dataclass(frozen=True, slots=True)
class Mount:
    source: str
    target: str
    device: int
    inode: int

    @classmethod
    def capture(cls, path: Path, target: str) -> Mount:
        try:
            source = path.resolve(strict=True)
            info = source.stat()
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "Missing bind source", target) from error
        except PermissionError as error:
            raise Problem(Reason.DENIED, "Bind source inaccessible", target) from error
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect bind source", target) from error
        if source != path or not stat.S_ISDIR(info.st_mode):
            raise Problem(Reason.INVALID, "Bind source must be a canonical directory", target)
        return cls(str(source), target, info.st_dev, info.st_ino)

    @property
    def writable(self) -> bool:
        return self.target in ("/cache", "/logs", "/output")

    def binding(self) -> str:
        mode = "" if self.writable else ",readonly"
        return f"type=bind,src={self.source},dst={self.target}{mode},bind-recursive=disabled"


def _validate_mounts(mounts: tuple[Mount, ...], serving: bool) -> None:
    targets = (
        ("/model", "/runtime", "/cache", "/logs") if serving else ("/model", "/runtime", "/output")
    )
    if tuple(m.target for m in mounts) != targets:
        raise Problem(Reason.INVALID, "Unexpected bind targets")
    for index, mount in enumerate(mounts):
        path = Path(mount.source)
        if (
            path.anchor != "/"
            or ".." in path.parts
            or path == Path("/")
            or not mount.source.isprintable()
            or any(c in mount.source for c in ',"')
        ):
            raise Problem(Reason.INVALID, "Unsafe bind source")
        for other in mounts[:index]:
            if (
                path.is_relative_to(other.source)
                or Path(other.source).is_relative_to(path)
                or (mount.device, mount.inode) == (other.device, other.inode)
            ):
                raise Problem(Reason.INVALID, "Bind sources overlap")


@dataclass(frozen=True, slots=True)
class Launch:
    """Only public adapter arguments belong here. No acquisition credentials."""

    kind: Literal["serve", "convert"]
    operation: str
    image: str
    uid: int
    gid: int
    command: tuple[str, ...] = field(repr=False)
    mounts: tuple[Mount, ...]
    gpu: GPU | None = None
    host_port: int | None = None
    container_port: int | None = None
    deny_egress: bool = False

    @property
    def devices(self) -> tuple[str, ...]:
        return ("/dev/kfd", self.gpu.render) if self.gpu else ()

    @property
    def groups(self) -> tuple[str, ...]:
        return tuple(str(group) for group in self.gpu.groups) if self.gpu else ()

    def _validate(self) -> None:
        serving = self.kind == "serve"
        if (
            self.kind not in ("serve", "convert")
            or not re.fullmatch("[a-f0-9]{32}", self.operation)
            or not re.fullmatch("sha256:[a-f0-9]{64}", self.image)
            or any(type(n) is not int or not 0 < n < 2**31 for n in (self.uid, self.gid))
        ):
            raise Problem(Reason.INVALID, "Invalid operation, image or execution identity")
        if (
            not isinstance(self.mounts, tuple)
            or not isinstance(self.command, tuple)
            or not self.command
            or not self.command[0].startswith("/")
            or any(
                not arg.isprintable()
                or re.search(
                    r"(?i)(?:secret|password|api[-_]?key|access[-_]?key|authorization|bearer|token\b|hf_|sk-|://)",
                    arg,
                )
                for arg in self.command
            )
        ):
            raise Problem(Reason.INVALID, "Unsafe or sensitive command argument")
        _validate_mounts(self.mounts, serving)
        if self.gpu and (
            not re.fullmatch("/dev/dri/renderD[0-9]+", self.gpu.render)
            or any(type(g) is not int or g <= 0 for g in self.gpu.groups)
        ):
            raise Problem(Reason.INVALID, "Invalid GPU access")
        ports = self.host_port, self.container_port
        if serving:
            if self.deny_egress:
                raise Problem(Reason.UNSUPPORTED, "Bridge publishing cannot enforce egress denial")
            if not self.gpu or any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
                raise Problem(Reason.INVALID, "Serving requires a GPU and valid port binding")
        elif ports != (None, None):
            raise Problem(Reason.INVALID, "Conversion cannot publish ports")

    def step(self, engine: Engine) -> Step:
        self._validate()
        if self.kind == "serve" and int(engine.version.partition(".")[0]) < 28:
            raise Problem(Reason.UNSUPPORTED, "Loopback publishing requires Docker 28 or newer")
        network = (
            ("loopback-publish", "egress-unrestricted")
            if self.kind == "serve"
            else ("network-none",)
        )
        return Step(
            self.kind,
            self.operation,
            (
                ("engine", canonical(asdict(engine))),
                ("launch", canonical(asdict(self))),
            ),
            access=(engine.route, *network),
        )

    def argv(self) -> tuple[str, ...]:
        self._validate()
        args = [
            "container",
            "create",
            "--pull=never",
            "--label",
            f"{LABEL}={self.operation}",
            "--user",
            f"{self.uid}:{self.gid}",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
        ]
        if self.kind == "serve":
            args.extend(
                (
                    "--network=bridge",
                    "--publish",
                    f"127.0.0.1:{self.host_port}:{self.container_port}/tcp",
                )
            )
        else:
            args.append("--network=none")
        for value in ENVIRONMENT:
            args.extend(("--env", value))
        for mount in self.mounts:
            args.extend(("--mount", mount.binding()))
        for device in self.devices:
            args.extend(("--device", f"{device}:{device}:rw"))
        for group in self.groups:
            args.extend(("--group-add", group))
        return (*args, "--entrypoint", self.command[0], self.image, *self.command[1:])
