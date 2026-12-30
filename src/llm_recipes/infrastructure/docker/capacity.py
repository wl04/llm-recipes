"""Local image storage observations. Filesystem reads never use the Docker route."""

import json
import os
import stat
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from llm_recipes.application.runtimes.capacity import Capacity
from llm_recipes.infrastructure.docker.policy import Engine

INFO = (
    "[{{json .ID}},{{json .ServerVersion}},{{json .DockerRootDir}},{{json .Driver}},"
    "{{json .DriverStatus}},{{with .Containerd}}{{json .Address}}{{else}}null{{end}}]"
)
_SERVICE = Path("/sys/fs/cgroup/system.slice/containerd.service/cgroup.procs")
_PROC = Path("/proc")
_CONFIG = Path("/etc/containerd/config.toml")
_ROOT = Path("/var/lib/containerd")
_SOCKETS = ("/run/containerd/containerd.sock", "/var/run/containerd/containerd.sock")


def _path(value: object) -> Path:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError
    path = Path(value)
    if path.anchor != "/" or path == Path("/") or ".." in path.parts or str(path) != value:
        raise ValueError
    return path


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    # O_PATH pins even a root-owned 0700 store without asking to list it.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in path.parts[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _volume(path: Path) -> tuple[int | None, int | None]:
    try:
        with _directory(path) as fd:
            device = os.fstat(fd).st_dev
            space = os.fstatvfs(fd)
    except OSError:
        return None, None
    if space.f_frsize <= 0 or not 0 <= space.f_bavail <= space.f_blocks:
        return None, None
    return device, space.f_bavail * space.f_frsize


def _started(pid: str) -> float:
    # Linux /proc/<pid>/stat field 22 counts clock ticks since boot. The command
    # in field 2 may contain spaces or parentheses. Use the lower bound for boot.
    fields = (_PROC / pid / "stat").read_text().rpartition(") ")[2].split()
    if len(fields) < 20:
        raise ValueError
    with (_PROC / "stat").open() as system:
        (boot,) = (int(line[6:]) for line in system if line.startswith("btime "))
    return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


def _options(pid: str) -> dict[str, str]:
    command = (_PROC / pid / "cmdline").read_bytes().decode().split("\0")
    if command[-1] or Path(command[0]).name != "containerd":
        raise ValueError
    options: dict[str, str] = {}
    args = iter(command[1:-1])
    for arg in args:
        name, separator, value = arg.partition("=")
        name = {"-c": "--config", "-a": "--address"}.get(name, name)
        if name not in ("--config", "--root", "--address") or name in options:
            raise ValueError
        options[name] = value if separator else next(args, "")
    return options


def _config(name: str | None, started: float) -> dict[str, object]:
    path = _CONFIG if name is None else _path(name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    with _directory(path.parent) as parent:
        # Renaming a directory can replace the config without changing the file's ctime.
        if os.fstat(parent).st_ctime >= started:
            raise ValueError
        try:
            fd = os.open(path.name, flags, dir_fd=parent)
        except FileNotFoundError:
            if name is not None:
                raise
            return {}
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
            raise ValueError
        config = tomllib.load(stream)
        if os.fstat(fd).st_ctime >= started:
            raise ValueError
        return config


def _containerd_root() -> Path:
    pid = _SERVICE.read_text().strip()
    if not pid.isascii() or not pid.isdecimal():
        raise ValueError
    options = _options(pid)
    config = _config(options.get("--config"), _started(pid))
    if _SERVICE.read_text().strip() != pid:
        raise ValueError
    version = config.get("version", 1)
    if type(version) is not int or version not in (1, 2, 3, 4):
        raise ValueError
    if config.get("imports", []) != [] or config.get("proxy_plugins", {}) != {}:
        raise ValueError
    plugins = config.get("plugins", {})
    if not isinstance(plugins, dict):
        raise ValueError
    for plugin in plugins.values():
        if not isinstance(plugin, dict) or plugin.get("root_path", "") != "":
            raise ValueError
    grpc = config.get("grpc", {})
    server = plugins.get("io.containerd.server.v1.grpc", {})
    if not isinstance(grpc, dict) or ("address" in server and "address" in grpc):
        raise ValueError
    address = options.get("--address", server.get("address", grpc.get("address", _SOCKETS[0])))
    if address not in _SOCKETS:
        raise ValueError
    return _path(options.get("--root", config.get("root", str(_ROOT))))


def observe(engine: Engine, info: str) -> Capacity:
    """Keep independent measurements when only one storage location is verified."""
    match json.loads(info):
        case [engine.daemon, engine.version, str(root), str(driver), list(status), address]:
            pass
        case _:
            return Capacity()
    if not all(
        isinstance(row, list) and len(row) == 2 and all(isinstance(item, str) for item in row)
        for row in status
    ):
        return Capacity()
    types = [value for key, value in status if key == "driver-type"]
    device, docker = _volume(_path(root))
    if driver == "overlay2" and not types:
        return Capacity(docker, layout="docker")
    if (
        driver != "overlayfs"
        or types != ["io.containerd.snapshotter.v1"]
        or address not in _SOCKETS
    ):
        return Capacity(docker)
    try:
        other, containerd = _volume(_containerd_root())
    except OSError, ValueError, RecursionError:
        return Capacity(docker)
    if docker is None or containerd is None:
        return Capacity(docker, containerd)
    if device == other:
        return Capacity(min(docker, containerd), layout="shared")
    return Capacity(docker, containerd, "separate")
