import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.infrastructure.docker import Docker, Engine
from llm_recipes.infrastructure.docker.policy import Launch, Mount
from llm_recipes.infrastructure.hardware import GPU
from llm_recipes.infrastructure.processes import Result

IMAGE = "sha256:" + "a" * 64
ID = "b" * 64
OP = "c" * 32
GPU_A = GPU("host", "0000:04:00.0", "0x7550", 42, "gfx1201", 1024, "/dev/dri/renderD130", (44, 109))
ENGINE = Engine("unix:///run/docker.sock", "daemon-a", "cached", "28.1.0")
LABEL = "llm-recipes.operation"
ENV = ["HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1", "HF_HUB_DISABLE_TELEMETRY=1"]


@pytest.fixture
def serving(tmp_path: Path) -> Launch:
    for name in ("model", "runtime", "cache", "logs", "output"):
        (tmp_path / name).mkdir()
    return Launch(
        "serve",
        OP,
        IMAGE,
        1000,
        1000,
        ("/runtime/start", "--model", "/model"),
        tuple(Mount.capture(tmp_path / n, "/" + n) for n in ("model", "runtime", "cache", "logs")),
        GPU_A,
        8080,
        8000,
    )


def test_argv_enforces_exact_least_privilege_when_serving(serving: Launch, tmp_path: Path) -> None:
    args = serving.argv()

    assert args == (
        "container",
        "create",
        "--pull=never",
        "--label",
        f"{LABEL}={OP}",
        "--user",
        "1000:1000",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--network=bridge",
        "--publish",
        "127.0.0.1:8080:8000/tcp",
        "--env",
        ENV[0],
        "--env",
        ENV[1],
        "--env",
        ENV[2],
        "--mount",
        f"type=bind,src={tmp_path}/model,dst=/model,readonly,bind-recursive=disabled",
        "--mount",
        f"type=bind,src={tmp_path}/runtime,dst=/runtime,readonly,bind-recursive=disabled",
        "--mount",
        f"type=bind,src={tmp_path}/cache,dst=/cache,bind-recursive=disabled",
        "--mount",
        f"type=bind,src={tmp_path}/logs,dst=/logs,bind-recursive=disabled",
        "--device",
        "/dev/kfd:/dev/kfd:rw",
        "--device",
        "/dev/dri/renderD130:/dev/dri/renderD130:rw",
        "--group-add",
        "44",
        "--group-add",
        "109",
        "--entrypoint",
        "/runtime/start",
        IMAGE,
        "--model",
        "/model",
    )
    assert "egress-unrestricted" in serving.step(ENGINE).access
    assert serving.step(ENGINE) != serving.step(replace(ENGINE, route="direct"))


def test_argv_disables_network_and_exposes_only_dedicated_output_when_converting(
    serving: Launch, tmp_path: Path
) -> None:
    conversion = replace(
        serving,
        kind="convert",
        gpu=None,
        host_port=None,
        container_port=None,
        mounts=(*serving.mounts[:2], Mount.capture(tmp_path / "output", "/output")),
    )

    args = conversion.argv()

    assert "--network=none" in args
    assert "--publish" not in args
    assert "--device" not in args
    assert f"type=bind,src={tmp_path}/output,dst=/output,bind-recursive=disabled" in args
    assert "egress-unrestricted" not in conversion.step(ENGINE).access


@pytest.mark.parametrize(
    "field", ["root", "short-image", "bad-port", "network", "gpu", "overlap", "secrets"]
)
def test_argv_refuses_unenforceable_policy_before_dispatch(serving: Launch, field: str) -> None:
    invalid = {
        "root": replace(serving, uid=0),
        "short-image": replace(serving, image="latest"),
        "bad-port": replace(serving, host_port=65536),
        "network": replace(serving, deny_egress=True),
        "gpu": replace(serving, gpu=None),
        "overlap": replace(
            serving, mounts=(*serving.mounts[:3], replace(serving.mounts[0], target="/logs"))
        ),
        "secrets": replace(serving, command=("/runtime/start", "--api-key", "secret")),
    }[field]

    with pytest.raises(Problem) as error:
        invalid.argv()

    assert "secret" not in str(error.value)
    assert "secret" not in repr(invalid)


def test_argv_serves_read_only_file_views_with_bounded_private_scratch(
    serving: Launch,
    tmp_path: Path,
) -> None:
    weights = tmp_path / "one.gguf"
    weights.write_bytes(b"test")
    pack = tmp_path / "pack"
    pack.mkdir()
    service = replace(
        serving,
        command=(*serving.command, "8192", "text", "plain", "served-id"),
        mounts=(
            Mount.capture(weights, "/model/one.gguf"),
            Mount.capture(pack, "/model/pack"),
            serving.mounts[1],
        ),
    )

    argv = service.argv()

    assert argv[-4:] == ("8192", "text", "plain", "served-id")
    assert "/tmp:rw,nosuid,nodev,noexec,size=1g,mode=1777" in argv
    assert "HOME=/tmp" in argv
    assert f"type=bind,src={weights},dst=/model/one.gguf,readonly,bind-recursive=disabled" in argv
    assert dict(service.step(ENGINE).inputs)["launch"]


@pytest.mark.parametrize(
    "alias", ["different-name", "same-view", "hardlink", "directory", "writable"]
)
def test_argv_forbids_overlapping_sources_outside_matching_draft_files(
    tmp_path: Path, serving: Launch, alias: str
) -> None:
    blob = tmp_path / "blob"
    blob.write_bytes(b"weights")
    other = tmp_path / "other"
    other.hardlink_to(blob)
    shared = Mount.capture(blob, "/model/tokenizer.json")
    draft = Mount.capture(blob, "/draft/tokenizer.json")
    alias_mount = {
        "different-name": replace(draft, target="/draft/config.json"),
        "same-view": replace(draft, target="/model/config.json"),
        "hardlink": Mount.capture(other, "/draft/tokenizer.json"),
        "directory": Mount.capture(tmp_path, "/draft"),
        "writable": Mount.capture(tmp_path, "/output"),
    }[alias]
    mounts: tuple[Mount, ...] = (shared, alias_mount, serving.mounts[1])
    if alias == "same-view":
        mounts = (shared, alias_mount, draft, serving.mounts[1])
    launch = replace(
        serving,
        command=(*serving.command, "tabbyapi", "4096", "draft", "4", "local"),
        mounts=mounts,
        container_port=8000,
    )

    with pytest.raises(Problem):
        launch.argv()


@pytest.mark.parametrize("suffix", [("pack", "bf16"), ("pack", "native"), ("projector",), ("mtp",)])
def test_argv_accepts_only_explicit_strata_conversions(
    serving: Launch,
    tmp_path: Path,
    suffix: tuple[str, ...],
) -> None:
    source = tmp_path / "one.gguf"
    source.write_bytes(b"test")
    command = ("/runtime/convert", "--model", "/model", "--output", "/output", *suffix)
    launch = Launch(
        "convert",
        OP,
        IMAGE,
        1000,
        1000,
        command,
        (
            Mount.capture(source, "/model/one.gguf"),
            serving.mounts[1],
            Mount.capture(tmp_path / "output", "/output"),
        ),
    )

    assert "--network=none" in launch.argv()
    with pytest.raises(Problem):
        replace(launch, command=(*command, "unexpected")).argv()
    with pytest.raises(Problem):
        replace(launch, gpu=serving.gpu).argv()


@pytest.mark.parametrize("fault", ["basename", "context", "port", "token", "extra"])
def test_argv_rejects_mismatched_model_and_authority_for_rad(
    tmp_path: Path, serving: Launch, fault: str
) -> None:
    path = tmp_path / "f.rad"
    path.write_bytes(b"fixture")
    argv = (*serving.command, "radiance", "4096", "f.rad", "local")
    launch = replace(
        serving,
        command=argv,
        container_port=8090,
        mounts=(Mount.capture(path, "/model/f.rad"), serving.mounts[1]),
    )
    assert "radiance" in launch.argv()

    invalid = {
        "basename": replace(launch, command=(*argv[:-2], "different.rad", "local")),
        "context": replace(launch, command=(*argv[:4], "4097", *argv[5:])),
        "port": replace(launch, container_port=8000),
        "token": replace(launch, command=(*argv[:-1], "--key=secret")),
        "extra": replace(launch, mounts=(*launch.mounts, serving.mounts[2])),
    }[fault]

    with pytest.raises(Problem):
        invalid.argv()


@pytest.mark.parametrize("target", ["/model/../runtime", "/model/m,ro", "/model/.env", "/output"])
def test_capture_refuses_unsafe_or_writable_file_mount(tmp_path: Path, target: str) -> None:
    source = tmp_path / "input"
    source.touch()

    with pytest.raises(Problem):
        Mount.capture(source, target)


class Daemon:
    def __init__(self, tmp_path: Path) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.daemon = "daemon-a"
        self.created = Result(0, ID)
        self.image = IMAGE
        self.id = ID
        self.status = "created"
        self.label = OP
        self.port = "127.0.0.1"
        self.root = tmp_path
        self.change_after = ""
        self.blocked = False

    def inspect(self) -> str:
        bindings = {"8000/tcp": [{"HostIp": self.port, "HostPort": "8080"}]}
        return json.dumps(
            [
                {
                    "Id": self.id,
                    "Image": self.image,
                    "Name": "/same",
                    "State": {"Status": self.status, "Running": self.status == "running"},
                    "Config": {
                        "Labels": {LABEL: self.label},
                        "User": "1000:1000",
                        "Env": ENV,
                        "Entrypoint": ["/runtime/start"],
                        "Cmd": ["--model", "/model"],
                    },
                    "Mounts": [
                        {
                            "Type": "bind",
                            "Source": str(self.root / n),
                            "Destination": "/" + n,
                            "RW": n in ("logs", "cache"),
                        }
                        for n in ("model", "runtime", "cache", "logs")
                    ],
                    "HostConfig": {
                        "NetworkMode": "bridge",
                        "PortBindings": bindings,
                        "ReadonlyRootfs": True,
                        "CapDrop": ["ALL"],
                        "SecurityOpt": ["no-new-privileges"],
                        "Privileged": False,
                        "GroupAdd": ["44", "109"],
                        "Devices": [
                            {"PathOnHost": d, "PathInContainer": d, "CgroupPermissions": "rw"}
                            for d in ("/dev/kfd", "/dev/dri/renderD130")
                        ],
                    },
                    "NetworkSettings": {"Ports": bindings if self.status == "running" else {}},
                }
            ]
        )

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2\n")
        assert argv[:9] == (
            "/usr/bin/sudo",
            "-n",
            "-N",
            "--",
            "/usr/bin/docker",
            "--config",
            "/proc/self",
            "--host",
            ENGINE.endpoint,
        )
        args = argv[9:]
        self.commands.append(args)
        if self.blocked:
            return Result(1, err="sudo: a password is required")
        if args[0] == "info":
            return Result(0, f"{self.daemon} 28.1.0")
        if args[:2] == ("image", "inspect"):
            assert args[-1] == IMAGE
            return Result(0, self.image)
        if args == ("container", "inspect", ID):
            return Result(0, self.inspect())
        if args[1] == self.change_after:
            self.daemon = "daemon-b"
        if args[:2] == ("container", "create"):
            return self.created
        assert args in [("container", "start", ID), ("container", "stop", ID)]
        self.status = "running" if args[1] == "start" else "exited"
        return Result(0, ID)


@pytest.fixture
def daemon(tmp_path: Path) -> Daemon:
    return Daemon(tmp_path)


def test_create_uses_pinned_route_and_issues_separate_exact_actions_when_verified(
    daemon: Daemon, serving: Launch
) -> None:
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (GPU_A,))

    receipt = docker.create(ENGINE, serving)
    assert receipt.instance.container == ID
    assert not docker.inspect(ENGINE, ID).running
    docker.start(receipt)
    assert docker.inspect(ENGINE, ID).running
    docker.stop(receipt)

    assert not docker.inspect(ENGINE, ID).running
    assert serving.argv() in daemon.commands
    assert ("container", "start", ID) in daemon.commands
    assert ("container", "stop", ID) in daemon.commands


@pytest.mark.parametrize("drift", ["daemon", "image", "gpu", "mount", "grant", "version"])
def test_create_blocks_before_effect_when_prerequisite_changed(
    daemon: Daemon, serving: Launch, tmp_path: Path, drift: str
) -> None:
    engine = ENGINE
    gpu = GPU_A
    if drift == "daemon":
        daemon.daemon = "other"
    if drift == "image":
        daemon.image = "sha256:" + "b" * 64
    if drift == "gpu":
        gpu = replace(gpu, unique_id=99)
    if drift == "mount":
        (tmp_path / "model").rename(tmp_path / "old")
        (tmp_path / "model").mkdir()
    if drift == "grant":
        daemon.blocked = True
    if drift == "version":
        engine = replace(engine, version="27.0.0")
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (gpu,))

    with pytest.raises(Problem) as error:
        docker.create(engine, serving)

    assert error.value.reason == {"grant": Reason.INTERACTIVE, "version": Reason.UNSUPPORTED}.get(
        drift, Reason.CHANGED
    )
    assert all("create" not in cmd for cmd in daemon.commands)


@pytest.mark.parametrize("fault", ["malformed", "abandoned", "daemon", "label", "bindings", "id"])
def test_create_preserves_uncertainty_without_retry_when_receipt_unproven(
    daemon: Daemon, serving: Launch, fault: str
) -> None:
    if fault == "malformed":
        daemon.created = Result(0, "short")
    if fault == "abandoned":
        daemon.created = Result(1, err="secret")
    if fault == "daemon":
        daemon.change_after = "create"
    if fault == "label":
        daemon.label = "another"
    if fault == "bindings":
        daemon.port = "0.0.0.0"
    if fault == "id":
        daemon.id = "d" * 64
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (GPU_A,))

    with pytest.raises(Problem) as error:
        docker.create(ENGINE, serving)

    assert error.value.reason == Reason.UNCERTAIN
    assert error.value.resource == OP
    assert "secret" not in str(error.value)
    assert [cmd[1] for cmd in daemon.commands if cmd[1] in ("create", "start", "stop")] == [
        "create"
    ]


def test_stop_refuses_same_name_when_container_replaced(daemon: Daemon, serving: Launch) -> None:
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (GPU_A,))
    receipt = docker.create(ENGINE, serving)
    docker.start(receipt)
    daemon.id = "d" * 64

    with pytest.raises(Problem) as error:
        docker.stop(receipt)

    assert error.value.reason == Reason.CHANGED
    assert all("stop" not in cmd for cmd in daemon.commands)


def test_start_requires_reconciliation_when_daemon_changes_after_dispatch(
    daemon: Daemon, serving: Launch
) -> None:
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (GPU_A,))
    receipt = docker.create(ENGINE, serving)
    daemon.change_after = "start"

    with pytest.raises(Problem) as error:
        docker.start(receipt)

    assert error.value.reason == Reason.UNCERTAIN
    assert daemon.commands.count(("container", "start", ID)) == 1


@pytest.mark.parametrize(
    "argument", ["--passwd=private", "--access_token=private", "--new=private"]
)
def test_step_rejects_credentials_before_persistence_when_adapter_supplies_access_token(
    serving: Launch,
    argument: str,
) -> None:
    launch = replace(serving, command=("/runtime/start", argument))

    with pytest.raises(Problem) as error:
        launch.step(ENGINE)

    assert "private" not in str(error.value)


def test_create_requires_reconciliation_when_gpu_changes_during_dispatch(
    daemon: Daemon, serving: Launch
) -> None:
    def devices() -> tuple[GPU, ...]:
        if serving.argv() in daemon.commands:
            return (replace(GPU_A, unique_id=98),)
        return (GPU_A,)

    with pytest.raises(Problem) as error:
        Docker(daemon, ENGINE.endpoint, gpus=devices).create(ENGINE, serving)

    assert error.value.reason == Reason.UNCERTAIN
    assert all("start" not in cmd for cmd in daemon.commands)


def test_create_uses_only_local_inputs_when_offline_review_is_complete(
    daemon: Daemon, serving: Launch
) -> None:
    review = Review("store", "serve", OP, (serving.step(ENGINE),), offline=True)
    docker = Docker(daemon, ENGINE.endpoint, gpus=lambda: (GPU_A,))

    review.require("store", review.digest)
    docker.create(ENGINE, serving)

    assert all(
        cmd[0] == "info"
        or cmd[:2] in {("image", "inspect"), ("container", "create"), ("container", "inspect")}
        for cmd in daemon.commands
    )
