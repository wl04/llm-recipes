import os
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.docker.policy import Route
from llm_recipes.infrastructure.processes import Result
from tests.execution.test_launch import ENGINE, IMAGE, OP

REFERENCE = "example/base@sha256:" + "b" * 64
BUNDLE = "d" * 64


@dataclass
class Registry:
    platform: str = "linux/amd64"
    built: str = IMAGE
    label: str = OP
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2\n")
        args = argv[9:]
        self.commands.append(args)
        if args[0] == "info":
            return Result(0, "daemon-a 28.1.0")
        if args[:2] == ("image", "pull"):
            return Result(0, "progress")
        if args[:2] == ("image", "inspect"):
            assert args[-1] in (REFERENCE, IMAGE)
            if args[-1] == REFERENCE:
                return Result(0, f"{IMAGE} {self.platform}")
            return Result(0, f"{IMAGE} {self.platform} {BUNDLE} {self.label}")
        if args[:2] == ("image", "ls"):
            # Docker 29 omits this untagged build result from the default listing.
            return Result(0, self.built if "--all" in args else "")
        if args[0] == "build":
            return Result(0, self.built)
        raise AssertionError(args)


def test_pull_checks_platform_and_pinned_reference_before_and_after_dispatch() -> None:
    registry = Registry()
    docker = Docker(registry, ENGINE.endpoint)

    identity = docker.pull_base(ENGINE, REFERENCE)

    assert identity == IMAGE
    assert ("image", "pull", "--quiet", "--platform=linux/amd64", REFERENCE) in registry.commands
    assert any(cmd[-1] == REFERENCE and cmd[1] == "inspect" for cmd in registry.commands)
    registry.platform = "linux/arm64"
    with pytest.raises(Problem):
        docker.base(ENGINE, REFERENCE)
    before = list(registry.commands)
    with pytest.raises(Problem):
        docker.pull_base(ENGINE, "example/base:latest")
    assert registry.commands == before


def test_build_verifies_unique_image_labels_and_unmodified_reviewed_context(tmp_path: Path) -> None:
    registry = Registry()
    docker = Docker(registry, ENGINE.endpoint)

    image = docker.build(ENGINE, tmp_path, BUNDLE, OP, network=True)

    assert image == IMAGE
    (build,) = [cmd for cmd in registry.commands if cmd[0] == "build"]
    assert build == (
        "build",
        "--quiet",
        "--pull=false",
        "--platform=linux/amd64",
        "--network=default",
        "--label",
        f"llm-recipes.operation={OP}",
        "--label",
        f"llm-recipes.bundle={BUNDLE}",
        str(tmp_path),
    )
    assert docker.built(ENGINE, BUNDLE, OP) == IMAGE
    for lookup in (cmd for cmd in registry.commands if cmd[:2] == ("image", "ls")):
        assert "--quiet" in lookup
        assert "--no-trunc" in lookup
        assert lookup[lookup.index("--filter") + 1] == f"label=llm-recipes.operation={OP}"
    assert len([cmd for cmd in registry.commands if cmd[0] == "build"]) == 1


@pytest.mark.parametrize(
    ("fault", "diagnostic"),
    [
        ("unknown", "No matching image"),
        ("foreign", "Runtime build identity changed"),
        ("multiple", "Multiple image results"),
        ("malformed", "invalid image ID"),
        ("wrong platform", "Runtime build identity changed"),
    ],
)
def test_build_preserves_uncertainty_on_unproven_completion(
    tmp_path: Path, fault: str, diagnostic: str
) -> None:
    registry = Registry()
    match fault:
        case "unknown":
            registry.built = ""
        case "foreign":
            registry.label = "foreign"
        case "multiple":
            registry.built = IMAGE + "\n" + IMAGE
        case "malformed":
            registry.built = "not-an-id"
        case "wrong platform":
            registry.platform = "linux/arm64"
    docker = Docker(registry, ENGINE.endpoint)

    with pytest.raises(Problem) as error:
        docker.build(ENGINE, tmp_path, BUNDLE, OP, network=False)

    assert error.value.reason == Reason.UNCERTAIN
    assert diagnostic in error.value.detail
    (build,) = [cmd for cmd in registry.commands if cmd[0] == "build"]
    assert "--network=none" in build


@pytest.mark.parametrize("cached", [False, True], ids=["direct", "sudo"])
@pytest.mark.parametrize("fail", [False, True], ids=["success", "error"])
def test_build_isolates_writable_state_for_each_buildx_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool, fail: bool
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    registry = Registry()
    configs: list[Path] = []
    engine = ENGINE if cached else replace(ENGINE, route="direct")

    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if argv == ("/usr/bin/sudo", "-V"):
            return registry(argv)
        prefix = ("/usr/bin/sudo", "-n", "-N", "--")
        if cached:
            assert argv[:4] == prefix
            argv = argv[4:]
        assert argv[:2] == ("/usr/bin/docker", "--config")
        assert argv[3:5] == ("--host", engine.endpoint)
        if argv[5] == "build":
            config = Path(argv[2])
            configs.append(config)
            assert not config.is_relative_to(tmp_path)
            if cached:
                assert config.parent == Path("/run")
                assert not config.exists(follow_symlinks=False)
            else:
                assert config.parent == Path("/tmp")
                assert stat.S_IMODE(config.stat().st_mode) == 0o700
                assert not list(config.iterdir())
                (config / "buildx" / "instances").mkdir(parents=True)
            if fail:
                return Result(1, err="build failed")
        else:
            assert argv[2] == "/proc/self"
        return registry((*prefix, *argv))

    docker = Docker(run, engine.endpoint)
    for _ in range(2):
        if fail:
            with pytest.raises(Problem) as error:
                docker.build(engine, tmp_path, BUNDLE, OP, network=False)
            assert error.value.reason == Reason.UNCERTAIN
        else:
            assert docker.build(engine, tmp_path, BUNDLE, OP, network=False) == IMAGE

    assert len(set(configs)) == 2
    assert all(not path.exists() for path in configs)


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("ERROR: mkdir /proc/self/buildx: no such file or directory", "Buildx cannot write"),
        ("ERROR: open /private/buildx/.lock: permission denied", "Buildx cannot write"),
        ("ERROR: no space left on device", "No space left"),
        ("ERROR: failed to solve: process /bin/sh did not complete", "BuildKit"),
        ("ERROR: the buildx component is missing or broken", "Buildx is unavailable"),
        ("sudo: a password is required", "Docker access"),
        ("Unknown tool output", "Docker build"),
    ],
)
def test_build_reports_safe_diagnostic_without_copying_untrusted_output(
    tmp_path: Path, diagnostic: str, expected: str
) -> None:
    private = "\x1b[31mhttps://alice:password@host/private?token=abc\nAuthorization: secret"

    def fail(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        return Result(17, out=private, err=f"{diagnostic}\n{private}")

    docker = Docker(Registry(), ENGINE.endpoint, long_run=fail)
    with pytest.raises(Problem) as error:
        docker.build(ENGINE, tmp_path, BUNDLE, OP, network=True)

    assert error.value.reason == Reason.UNCERTAIN
    detail = error.value.detail
    assert expected in detail
    assert "exit 17" in detail
    assert "Reconcile in Jobs" in detail
    assert not any(value in detail for value in ("alice", "secret", "private", "\x1b", "abc"))


VISION_FAILURE = (
    'process "/bin/sh -c cmake -S /opt/src/strata/tools/vision -B /opt/build/vision '
    '&& cmake --build /opt/build/vision --target strata-vision --parallel 4" '
    "did not complete successfully: exit code: 1"
)


def test_build_reports_failed_vision_step_when_buildkit_rejects_and_no_image_exists(
    tmp_path: Path,
) -> None:
    registry = Registry(built="")

    def fail(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        text = f"secret=private\nERROR: failed to build: failed to solve: {VISION_FAILURE}"
        return Result(1, err=text)

    docker = Docker(registry, ENGINE.endpoint, long_run=fail)
    with pytest.raises(Problem) as error:
        docker.build(ENGINE, tmp_path, BUNDLE, OP, network=True)

    assert error.value.reason == Reason.FAILED
    assert error.value.detail == "Strata vision CMake step failed (exit 1)"
    assert any(cmd[:2] == ("image", "ls") for cmd in registry.commands)


@pytest.mark.parametrize("fault", ["image", "access", "changed", "transport", "signal", "stdout"])
def test_build_preserves_claim_when_failure_or_absence_is_unproven(
    tmp_path: Path, fault: str
) -> None:
    registry = Registry(built=IMAGE if fault == "image" else "")
    inspected = False

    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        nonlocal inspected
        if argv[9:10] == ("build",):
            detail = "rpc error: connection lost" if fault == "transport" else VISION_FAILURE
            return Result(
                -9 if fault == "signal" else 1,
                IMAGE if fault == "stdout" else "",
                f"ERROR: failed to solve: {detail}",
            )
        if argv[9:11] == ("image", "ls"):
            inspected = True
            if fault == "access":
                return Result(1, err="permission denied")
        if inspected and fault == "changed" and argv[9:10] == ("info",):
            return Result(0, "other 28.1.0")
        return registry(argv)

    with pytest.raises(Problem) as error:
        Docker(run, ENGINE.endpoint).build(ENGINE, tmp_path, BUNDLE, OP, network=True)

    assert error.value.reason == Reason.UNCERTAIN
    assert "Reconcile in Jobs" in error.value.detail


@pytest.mark.parametrize("route", ["direct", "cached"])
def test_recovery_refuses_label_text_in_error_and_isolates_history_queries(
    tmp_path: Path, route: Route
) -> None:
    configs = []
    engine = replace(ENGINE, route=route)

    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2")
        command = argv[4:] if route == "cached" else argv
        args = command[5:]
        if args[0] == "info":
            return Result(0, "daemon-a 28.1.0")
        if args[:2] == ("image", "ls"):
            return Result(0)
        assert args[:4] == ("buildx", "--builder", "default", "history")
        configs.append(Path(command[2]))
        if args[4] == "ls":
            return Result(0, "unrelated")
        assert args[4] == "inspect"
        # A record without either label puts a forged pair in its server error.
        assert "operation={{range .Labels}}" in args[-2]
        assert "bundle={{range .Labels}}" in args[-2]
        assert "error={{.Error.Message}}" in args[-2]
        forged = f'operation="{OP}" bundle="{BUNDLE}" error={VISION_FAILURE}'
        return Result(0, f"operation= bundle= error={forged}")

    with pytest.raises(Problem) as error:
        Docker(run, engine.endpoint).built(engine, BUNDLE, OP, reconcile=tmp_path)

    assert error.value.reason == Reason.UNCERTAIN
    assert len(set(configs)) == 2
    assert all(path.parent == Path("/run" if route == "cached" else "/tmp") for path in configs)


@pytest.mark.parametrize("fault", ["unowned", "writable", "symlink", "occupied", "inaccessible"])
def test_build_refuses_unsafe_privileged_config_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    original = Path.lstat

    def observe(path: Path) -> os.stat_result:
        if path == Path("/run"):
            mode = stat.S_IFDIR | 0o755
            if fault == "writable":
                mode |= 0o020
            if fault == "symlink":
                mode = stat.S_IFLNK | 0o777
            uid = 1000 if fault == "unowned" else 0
            return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
        if path.parent == Path("/run"):
            if fault == "inaccessible":
                raise PermissionError
            if fault == "occupied":
                return os.stat_result((stat.S_IFLNK, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            raise FileNotFoundError
        return original(path)

    monkeypatch.setattr(Path, "lstat", observe)
    registry = Registry()
    docker = Docker(registry, ENGINE.endpoint)

    with pytest.raises(Problem) as error:
        docker.build(ENGINE, tmp_path, BUNDLE, OP, network=False)

    assert error.value.reason == Reason.UNAVAILABLE
    assert not any(cmd[0] == "build" for cmd in registry.commands)


def test_build_keeps_both_diagnostics_when_the_post_build_probe_fails(tmp_path: Path) -> None:
    dispatched = False
    registry = Registry()

    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        nonlocal dispatched
        if argv[9:10] == ("build",):
            dispatched = True
            return Result(1, err="no space left on device\nprivate data")
        if dispatched and argv[9:10] == ("info",):
            return Result(1, err="daemon unavailable: private data")
        return registry(argv)

    with pytest.raises(Problem) as error:
        Docker(run, ENGINE.endpoint).build(ENGINE, tmp_path, BUNDLE, OP, network=False)

    assert error.value.reason == Reason.UNCERTAIN
    assert "No space left on device (exit 1)" in error.value.detail
    assert "Docker inspection unavailable" in error.value.detail
    assert "Reconcile in Jobs" in error.value.detail
    assert "private data" not in error.value.detail
