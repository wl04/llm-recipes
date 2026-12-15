"""Read Linux host and AMD device identity without opening the devices."""

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial, wraps
from pathlib import Path

from llm_recipes.application.diagnostics import Check
from llm_recipes.domain.contracts import Problem, Reason, digest


def _probe[**P, T](read: Callable[P, T]) -> Callable[P, T]:
    @wraps(read)
    def checked(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return read(*args, **kwargs)
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "Host resource missing") from error
        except PermissionError as error:
            raise Problem(Reason.DENIED, "Host access denied") from error
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Host probe unavailable") from error
        except (KeyError, ValueError) as error:
            raise Problem(Reason.FAILED, "Malformed host evidence") from error

    return checked


def _text(path: Path, limit: int = 65536) -> str:
    with path.open("rb") as source:
        content = source.read(limit + 1)
    if len(content) > limit:
        raise Problem(Reason.FAILED, "Host probe output limit exceeded")
    return content.decode("ascii").strip()


@dataclass(frozen=True, slots=True)
class Node:
    number: str
    group: int


def _node(path: Path) -> Node:
    info = path.lstat()
    if not stat.S_ISCHR(info.st_mode):
        raise Problem(Reason.CHANGED, "Not a character device")
    if not os.access(path, os.R_OK | os.W_OK):
        raise PermissionError
    return Node(f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}", info.st_gid)


@dataclass(frozen=True, slots=True)
class GPU:
    host: str
    pci: str
    device: str
    unique_id: int
    gfx: str
    vram_bytes: int
    render: str
    groups: tuple[int, ...]

    @property
    def claim(self) -> str:
        return f"gpu:{self.host}:{self.pci}"


@_probe
def _storage(path: Path) -> str:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise Problem(Reason.INVALID, "Storage is not a directory")
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise PermissionError
    return f"{info.st_dev}:{info.st_ino}"


@dataclass(frozen=True, slots=True)
class LinuxHost:
    root: Path = Path("/")
    node: Callable[[Path], Node] = _node

    @_probe
    def identity(self) -> str:
        machine = _text(self.root / "etc/machine-id")
        if not re.fullmatch("[0-9a-f]{32}", machine) or int(machine, 16) == 0:
            raise ValueError
        return digest(("llm-recipes", machine))

    @_probe
    def gpus(self) -> tuple[GPU, ...]:
        host = self.identity()
        devices = []
        for pci in sorted((self.root / "sys/bus/pci/devices").iterdir()):
            vendor = _text(pci / "vendor")
            if not re.fullmatch("0x[a-f0-9]{4}", vendor):
                raise ValueError
            if vendor != "0x1002":
                continue
            category = _text(pci / "class")
            if not re.fullmatch("0x[a-f0-9]{6}", category):
                raise ValueError
            if not category.startswith("0x03"):
                continue
            if not re.fullmatch(r"[a-f0-9]{4}:[a-f0-9]{2}:[a-f0-9]{2}\.[0-7]", pci.name):
                raise ValueError
            if (pci / "driver").readlink().name != "amdgpu":
                raise Problem(Reason.UNSUPPORTED, "AMD GPU driver is not amdgpu")
            (render,) = [
                d for d in (pci / "drm").iterdir() if re.fullmatch("renderD[0-9]+", d.name)
            ]
            device = _text(pci / "device")
            vram = int(_text(pci / "mem_info_vram_total"))
            if vram <= 0 or not re.fullmatch("0x[0-9a-f]{4}", device):
                raise ValueError
            kfd = self._kfd()
            node = self.node(self.root / "dev/dri" / render.name)
            minor = int(render.name.removeprefix("renderD"))
            if node.number != _text(render / "dev") or node.number != f"226:{minor}":
                raise Problem(Reason.CHANGED, "Render node identity changed")
            unique_id, gfx = self._topology(minor)
            devices.append(
                GPU(
                    host,
                    pci.name,
                    device,
                    unique_id,
                    gfx,
                    vram,
                    f"/dev/dri/{render.name}",
                    tuple(sorted({kfd.group, node.group})),
                )
            )
        return tuple(devices)

    @_probe
    def _kfd(self) -> Node:
        node = self.node(self.root / "dev/kfd")
        if node.number != _text(self.root / "sys/class/misc/kfd/dev"):
            raise Problem(Reason.CHANGED, "KFD identity changed")
        return node

    def _topology(self, minor: int) -> tuple[int, str]:
        matches = []
        for path in (self.root / "sys/class/kfd/kfd/topology/nodes").iterdir():
            props = dict(line.split(maxsplit=1) for line in _text(path / "properties").splitlines())
            if props.get("drm_render_minor") == str(minor):
                matches.append(props)
        (gpu,) = matches
        major, version = divmod(int(gpu["gfx_target_version"]), 10000)
        minor_version, revision = divmod(version, 100)
        if major <= 0 or minor_version > 9 or revision > 15:
            raise ValueError
        return int(gpu["unique_id"]), f"gfx{major}{minor_version}{revision:x}"

    def _inventory(self) -> str:
        devices = self.gpus()
        if not devices:
            raise Problem(Reason.MISSING, "No AMD GPU found")
        return "; ".join(
            f"{d.claim} {d.device} {d.unique_id} {d.gfx} {d.vram_bytes} {d.render}" for d in devices
        )

    @_probe
    def _rocm(self) -> str:
        version = _text(self.root / "opt/rocm/.info/version")
        if not re.fullmatch(r"[0-9][0-9a-zA-Z.+-]{0,63}", version):
            raise ValueError
        return version

    @_probe
    def _port(self, port: int) -> str:
        if type(port) is not int or not 1 <= port <= 65535:
            raise Problem(Reason.INVALID, "Invalid port")
        for table in ("tcp", "tcp6"):
            header, *rows = _text(self.root / "proc/net" / table, 1 << 20).splitlines()
            if "local_address" not in header:
                raise ValueError
            for row in rows:
                _, local, _, state, *_ = row.split()
                _, local_port = local.split(":")
                if not re.fullmatch("[A-F0-9]{2}", state):
                    raise ValueError
                if state == "0A" and int(local_port, 16) == port:
                    raise Problem(Reason.CONFLICT, "TCP listener detected", remedy="Review port")
        return "No listener detected"

    @_probe
    def _tool(self, name: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise ValueError
        path = self.root / "usr/bin" / name
        if not stat.S_ISREG(path.stat().st_mode) or not os.access(path, os.X_OK):
            raise PermissionError
        return "Installed"

    def checks(
        self, storage: Path, ports: tuple[int, ...] = (), optional_tools: tuple[str, ...] = ()
    ) -> tuple[Check, ...]:
        return (
            Check("host", self.identity),
            Check("storage", partial(_storage, storage)),
            Check("rocm", self._rocm, optional=True),
            Check("kfd", lambda: self._kfd().number),
            Check("gpu", self._inventory),
            *(Check(f"port:{port}", partial(self._port, port)) for port in ports),
            *(Check(name, partial(self._tool, name), optional=True) for name in optional_tools),
        )
