import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.runtimes.capacity import Capacity
from llm_recipes.infrastructure.docker import Docker, Engine, capacity
from llm_recipes.infrastructure.processes import Result

ENGINE = Engine("unix:///run/docker.sock", "daemon-a", "direct", "29.1.0")
ADDRESS = "/run/containerd/containerd.sock"
SNAPSHOTTER = [["driver-type", "io.containerd.snapshotter.v1"]]


class Host:
    def __init__(self, home: Path) -> None:
        self.docker = home / "custom docker"
        self.containerd = home / "containerd"
        self.service = home / "cgroup.procs"
        self.command = home / "12/cmdline"
        self.config = home / "config.toml"
        self.commands: list[tuple[str, ...]] = []
        self.info = Result(0, self.report())
        self.after = Result(0, "daemon-a 29.1.0")

    def report(self, address: str | None = ADDRESS, daemon: str = "daemon-a") -> str:
        return json.dumps([daemon, "29.1.0", str(self.docker), "overlayfs", SNAPSHOTTER, address])

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        self.commands.append(argv)
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17")
        if argv[-1] == "{{.ID}} {{.ServerVersion}}":
            if any("DockerRootDir" in cmd[-1] for cmd in self.commands):
                return self.after
            return Result(0, "daemon-a 29.1.0")
        assert all(name in argv[-1] for name in ("DockerRootDir", "DriverStatus", "Containerd"))
        return self.info


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    local = Host(tmp_path)
    local.docker.mkdir(mode=0o000)
    local.containerd.mkdir()
    local.service.write_text("12\n")
    local.command.parent.mkdir()
    local.command.write_bytes(b"/usr/bin/containerd\0")
    local.config.write_text('disabled_plugins = ["cri"]\n')
    # Simulate a service started after the fixture configuration was installed.
    (tmp_path / "stat").write_text("btime 4102444800\n")
    (local.command.parent / "stat").write_text("12 (containerd) S " + "0 " * 18 + "100\n")
    monkeypatch.setattr(capacity, "_SERVICE", local.service)
    monkeypatch.setattr(capacity, "_PROC", tmp_path)
    monkeypatch.setattr(capacity, "_CONFIG", local.config)
    monkeypatch.setattr(capacity, "_ROOT", local.containerd)
    return local


def test_capacity_measures_classic_custom_root_without_read_access(host: Host) -> None:
    host.info = Result(
        0, json.dumps(["daemon-a", "29.1.0", str(host.docker), "overlay2", [], None])
    )

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "docker"
    assert result.docker is not None
    assert result.docker > 0
    assert result.containerd is None
    for command in host.commands:
        assert command[:-1] == (
            "/usr/bin/docker",
            "--config",
            "/proc/self",
            "--host",
            ENGINE.endpoint,
            "info",
            "--format",
        )


@pytest.mark.parametrize("removed", [True, False])
def test_capacity_omits_image_store_when_configuration_changed_after_start(
    host: Host, removed: bool
) -> None:
    (host.config.parent / "stat").write_text("btime 946684800\n")
    if removed:
        host.config.unlink()
    else:
        host.config.write_text(f'root = "{host.docker}"\n')

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "unknown"
    assert result.docker is not None
    assert result.containerd is None


def test_capacity_omits_image_store_when_config_directory_was_replaced(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    replacement = host.config.parent / "replacement"
    replacement.mkdir()
    (replacement / host.config.name).write_text(f'root = "{host.docker}"\n')
    directory = replacement.rename(host.config.parent / "containerd-config")
    monkeypatch.setattr(capacity, "_CONFIG", directory / host.config.name)
    # The directory was renamed after startup; its existing file predates startup.
    fstat = os.fstat
    inode = directory.stat().st_ino

    def timestamp(fd: int) -> os.stat_result:
        observed = fstat(fd)
        if observed.st_ino == inode:
            return os.stat_result((*observed[:9], 4_102_444_900))
        return observed

    monkeypatch.setattr(os, "fstat", timestamp)

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "unknown"
    assert result.docker is not None
    assert result.containerd is None


@pytest.mark.parametrize("address", [ADDRESS, "/var/run/containerd/containerd.sock"])
def test_capacity_counts_shared_default_storage_once_on_cached_route(
    host: Host, address: str
) -> None:
    host.config.unlink()
    host.info = Result(0, host.report(address))

    result = Docker(host, ENGINE.endpoint).capacity(replace(ENGINE, route="cached"))

    assert result.layout == "shared"
    assert result.docker is not None
    assert result.docker > 0
    assert result.containerd is None
    for command in host.commands:
        if command != ("/usr/bin/sudo", "-V"):
            assert command[:5] == ("/usr/bin/sudo", "-n", "-N", "--", "/usr/bin/docker")
            assert command[-3:-1] == ("info", "--format")


@pytest.mark.parametrize("override", [False, True])
def test_capacity_distinguishes_zero_available_on_custom_split_store(
    host: Host, monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    store = host.config.parent / "images"
    store.mkdir()
    config = host.config.with_name("alternative.toml")
    config.write_text(f'root = "{host.containerd if override else store}"\n')
    args = ["containerd", "-c", str(config)]
    if override:
        args += [f"--root={store}", "--address", ADDRESS]
    host.command.write_bytes(("\0".join(args) + "\0").encode())
    inode = store.stat().st_ino
    fstat = os.fstat

    def device(fd: int) -> os.stat_result:
        raw = fstat(fd)
        return os.stat_result((*raw[:2], 123456, *raw[3:])) if raw.st_ino == inode else raw

    def space(fd: int) -> os.statvfs_result:
        available = 0 if fstat(fd).st_ino == inode else 7
        return os.statvfs_result((4096, 512, 100, 12, available, 0, 0, 0, 0, 0))

    monkeypatch.setattr(os, "fstat", device)
    monkeypatch.setattr(os, "fstatvfs", space)

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result == Capacity(3584, 0, "separate")


@pytest.mark.parametrize(
    "failure", ["endpoint", "version", "response", "after", "expired", "bad", "path", "status"]
)
def test_capacity_discards_unverified_observation_on_scope_or_query_failure(
    host: Host, failure: str
) -> None:
    engine = replace(ENGINE, route="cached")
    match failure:
        case "endpoint":
            engine = replace(engine, endpoint="unix:///var/run/docker.sock")
        case "version":
            engine = replace(engine, version="29.2.0")
        case "response":
            host.info = Result(0, host.report(daemon="daemon-b"))
        case "after":
            host.after = Result(0, "daemon-b 29.1.0")
        case "expired":
            host.info = Result(1, err="sudo: a password is required")
        case "path":
            host.docker = Path("relative")
            host.info = Result(0, host.report())
        case "status":
            host.info = Result(
                0, json.dumps(["daemon-a", "29.1.0", str(host.docker), "overlay2", [[]], None])
            )
        case "bad":
            host.info = Result(0, "not JSON")

    result = Docker(host, ENGINE.endpoint).capacity(engine)

    assert result == Capacity()
    assert all(command[0] == "/usr/bin/sudo" for command in host.commands)


@pytest.mark.parametrize(
    "failure",
    [
        "address",
        "missing",
        "ambiguous",
        "process",
        "option",
        "config",
        "symlink",
        "linked_config",
        "linked_parent",
        "empty",
    ],
)
def test_capacity_retains_only_docker_when_containerd_is_unverified(
    host: Host, failure: str
) -> None:
    match failure:
        case "address":
            host.info = Result(0, host.report("/run/another.sock"))
        case "missing":
            host.service.unlink()
        case "ambiguous":
            host.service.write_text("12\n42\n")
        case "process":
            host.command.write_bytes(b"/usr/bin/containerd-shim\0")
        case "option":
            host.command.write_bytes(b"containerd\0--unknown\0")
        case "config":
            host.command.write_bytes(b"containerd\0--config\0relative.toml\0")
        case "linked_parent":
            link = host.config.parent / "linked"
            link.symlink_to(host.config.parent)
            host.command.write_bytes(f"containerd\0--config={link / host.config.name}\0".encode())
        case "linked_config":
            target = host.config.rename(host.config.with_suffix(".other"))
            host.config.symlink_to(target)
        case "empty":
            host.command.write_bytes(b"")
        case "symlink":
            host.containerd.rmdir()
            host.containerd.symlink_to(host.docker)

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "unknown"
    assert result.docker is not None
    assert result.containerd is None


@pytest.mark.parametrize(
    "config",
    [
        "not TOML",
        'imports = ["/other.toml"]',
        'root = "../relative"',
        "root = 0",
        '[proxy_plugins.overlayfs]\ntype = "snapshot"',
        'version = "invalid"',
        '[grpc]\naddress = "/run/other.sock"',
        '[plugins."io.containerd.server.v1.grpc"]\naddress = "/run/other.sock"',
        '[plugins."io.containerd.snapshotter.v1.overlayfs"]\nroot_path = "/custom"',
    ],
)
def test_capacity_omits_containerd_for_unsupported_configuration(host: Host, config: str) -> None:
    host.config.write_text(config)

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "unknown"
    assert result.docker is not None
    assert result.containerd is None


def test_capacity_retains_containerd_when_docker_stat_is_denied(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    inode = host.docker.stat().st_ino
    statvfs = os.fstatvfs

    def denied(fd: int) -> os.statvfs_result:
        if os.fstat(fd).st_ino == inode:
            raise PermissionError
        return statvfs(fd)

    monkeypatch.setattr(os, "fstatvfs", denied)

    result = Docker(host, ENGINE.endpoint).capacity(ENGINE)

    assert result.layout == "unknown"
    assert result.docker is None
    assert result.containerd is not None
