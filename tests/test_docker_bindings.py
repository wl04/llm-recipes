import json
from collections.abc import Callable
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess

import pytest
from docker_bindings import inspect_overlapping_bindings, inspect_recorded_bindings
from docker_endpoint import DockerEngine
from serving_engines import remember_serving_engine

IDENTITY = "b" * 64


class FakeMountObserver:
    def __init__(self, observe: Callable[..., str]) -> None:
        self.observe = observe
        self.endpoint = "unix:///fixture.sock"

    def identity(self) -> str:
        return "engine"

    def resolve_mount_source(self, path: Path) -> Path:
        return path.resolve(strict=True)


def test_inspect_bindings_reports_a_stopped_container_mounting_an_ancestor(tmp_path: Path) -> None:
    root = tmp_path / "models"
    scope = root / "recipes/example"
    scope.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    engine = fake_engine([bind(alias, writable=False)])

    (binding,) = inspect_overlapping_bindings((scope,), engine=engine)

    assert binding.container == IDENTITY
    assert binding.state == "exited"
    assert binding.source == root
    assert binding.destination == "/data"
    assert not binding.writable


def test_inspect_bindings_ignores_disjoint_bind_and_tmpfs(tmp_path: Path) -> None:
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    scope = tmp_path / "recipe"
    scope.mkdir()
    engine = fake_engine(
        [
            bind(unrelated),
            {"Type": "tmpfs", "Source": "", "Destination": "/tmp", "RW": True},
        ]
    )

    matches = inspect_overlapping_bindings((scope,), engine=engine)

    assert matches == ()


@pytest.mark.parametrize("source", ["relative", ""])
def test_inspect_bindings_rejects_invalid_host_source(tmp_path: Path, source: str) -> None:
    mount = {"Type": "bind", "Source": source, "Destination": "/data", "RW": True}

    with pytest.raises(ValueError, match="mount"):
        inspect_overlapping_bindings((tmp_path,), engine=fake_engine([mount]))


def test_inspect_bindings_rejects_container_set_change_during_observation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="changed"):
        inspect_overlapping_bindings((tmp_path,), engine=fake_engine([], final_ids=""))


def test_inspect_bindings_refuses_daemon_change_during_pinned_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = str(tmp_path / "pinned.sock")
    alias = tmp_path / "socket"
    alias.symlink_to(socket)
    identities = iter(["daemon-before", "daemon-after"])

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str] | CompletedProcess[bytes]:
        if argv[2] == "realpath":
            assert argv[-1] == str(tmp_path)
            return CompletedProcess(argv, 0, str(tmp_path).encode() + b"\0")
        assert argv[:3] == ["sudo", "-n", "docker"]
        if argv[3:5] == ["context", "inspect"]:
            return CompletedProcess(argv, 0, f"unix://{alias}\n")
        assert argv[3:5] == ["--host", f"unix://{socket}"]
        if argv[5] == "info":
            return CompletedProcess(argv, 0, next(identities))
        assert argv[5:7] == ["container", "ls"]
        return CompletedProcess(argv, 0, "")

    monkeypatch.setattr("docker_endpoint.subprocess.run", run)

    with pytest.raises(ValueError, match="daemon changed"):
        inspect_overlapping_bindings((tmp_path,))


@pytest.mark.parametrize("consistent", [False, True])
def test_inspect_bindings_checks_both_volume_records(
    tmp_path: Path,
    consistent: bool,
) -> None:
    source = tmp_path / "models"
    source.mkdir()
    mountpoint = tmp_path / "docker/volume"
    mountpoint.mkdir(parents=True)
    container = fake_engine(
        [
            {
                "Type": "volume",
                "Name": "weights",
                "Destination": "/weights",
                "RW": True,
                "Source": str(mountpoint if consistent else source),
                "Driver": "local",
            }
        ]
    )

    def docker(*args: str) -> str:
        if args == ("volume", "inspect", "weights"):
            return json.dumps(
                [
                    {
                        "Name": "weights",
                        "Driver": "local",
                        "Mountpoint": str(mountpoint),
                        "Options": {"device": str(source), "type": "none", "o": "bind,rw"},
                    }
                ]
            )
        return container.observe(*args)

    engine = FakeMountObserver(docker)
    if not consistent:
        with pytest.raises(ValueError, match="source disagrees"):
            inspect_overlapping_bindings((source,), engine=engine)
    else:
        (binding,) = inspect_overlapping_bindings((source,), engine=engine)
        assert binding.source == source
        assert binding.writable


def test_inspect_bindings_refuses_unresolved_privileged_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "other/location"
    scope = tmp_path / "recipe"
    scope.mkdir()
    container = fake_engine([bind(source)])
    engine = DockerEngine("unix:///tmp/engine.sock", interactive=False)

    def run(argv: list[str], **_kwargs: object) -> CompletedProcess[str] | CompletedProcess[bytes]:
        if argv[2] == "realpath":
            assert argv[:2] == ["sudo", "-n"]
            if argv[-1] == str(scope):
                return CompletedProcess(argv, 0, str(scope).encode() + b"\0")
            assert argv[-1] == str(source)
            raise CalledProcessError(1, argv, stderr=b"Permission denied")
        assert argv[:5] == ["sudo", "-n", "docker", "--host", engine.endpoint]
        result = "engine" if argv[5] == "info" else container.observe(*argv[5:])
        return CompletedProcess(argv, 0, result)

    monkeypatch.setattr("docker_endpoint.subprocess.run", run)

    with pytest.raises(ValueError, match=r"resolve Docker mount source.*Permission denied"):
        inspect_overlapping_bindings((scope,), engine=engine)


def test_inspect_recorded_bindings_finds_mounts_on_the_former_launch_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    former = DockerEngine("unix:///first.sock", interactive=False)
    current = DockerEngine("unix:///other.sock", interactive=False)
    scope = tmp_path / "recipe"
    scope.mkdir()
    container = fake_engine([bind(scope)])
    remember_serving_engine(tmp_path, former, "daemon-a")

    def observe(engine: DockerEngine, *args: str) -> str:
        if args[0] == "info":
            return "daemon-a" if engine == former else "daemon-b"
        return container.observe(*args) if engine == former else ""

    monkeypatch.setattr(DockerEngine, "observe", observe)
    monkeypatch.setattr(DockerEngine, "resolve_mount_source", lambda _engine, path: path)

    (binding,) = inspect_recorded_bindings([scope], prefix=tmp_path, current=current)

    assert binding.container == IDENTITY
    assert binding.state == "exited"
    assert binding.source == scope


def bind(source: Path, *, writable: bool = True) -> dict[str, object]:
    return {"Type": "bind", "Source": str(source), "Destination": "/data", "RW": writable}


def fake_engine(
    mounts: list[dict[str, object]],
    *,
    final_ids: str = IDENTITY,
) -> FakeMountObserver:
    snapshots = iter([IDENTITY, final_ids])

    def docker(*command: str) -> str:
        if command == ("container", "ls", "--all", "--quiet", "--no-trunc"):
            return next(snapshots)
        assert command == ("container", "inspect", IDENTITY)
        return json.dumps([{"Id": IDENTITY, "State": {"Status": "exited"}, "Mounts": mounts}])

    return FakeMountObserver(docker)
