"""Pinned build planning and execution without Docker or GPU access."""

import fcntl
import json
import subprocess
from pathlib import Path

import build_runtime
import pytest

IMAGE_ID = "sha256:" + "a" * 64


def runtime_inputs(tmp_path: Path) -> tuple[Path, Path]:
    runtime = tmp_path / "runtimes/example"
    context = runtime / "container"
    context.mkdir(parents=True)
    (context / "Dockerfile").write_text("FROM scratch\n")
    (context / "helper.py").write_text("print('locked')\n")
    pins = runtime / "releases/v1-test"
    (pins / "container").mkdir(parents=True)
    (pins / "runtime.json").write_text(
        json.dumps(
            {
                "image": "example:pinned",
                "engine": "example",
                "engine_version": "1",
            }
        )
    )
    (pins / "container/versions.lock.json").write_text(
        json.dumps(
            {
                "base_image": "example/base@sha256:" + "b" * 64,
            }
        )
    )
    return runtime, pins


def test_plan_build_uses_exact_selected_inputs_without_creating_state(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)

    plan = build_runtime.plan_build(runtime, pins)

    assert plan.image == "example:pinned"
    assert plan.pins == pins
    assert plan.runtime == runtime
    assert len(plan.fingerprint) == 64
    assert not (tmp_path / "prefix").exists()


def test_execute_build_records_immutable_identity_from_iidfile(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    plan = build_runtime.plan_build(runtime, pins)
    commands: list[list[str]] = []

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        commands.append(command)
        if command[2] == "build":
            assert "--label" in command
            context = Path(command[-1])
            assert (context / "versions.lock.json").read_bytes() == (
                pins / "container/versions.lock.json"
            ).read_bytes()
            assert (context / "helper.py").read_text() == "print('locked')\n"
            Path(command[command.index("--iidfile") + 1]).write_text(IMAGE_ID)
        else:
            assert command == ["sudo", "docker", "image", "tag", IMAGE_ID, "example:pinned"]
        return 0

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, IMAGE_ID, "")

    result = build_runtime.execute_build(
        plan, run=run, capture=capture, prefix=tmp_path / "prefix", revision={"commit": "test"}
    )

    assert result["image_id"] == IMAGE_ID
    assert result["build_inputs_sha256"] == plan.fingerprint
    receipt = next((tmp_path / "prefix/builds").rglob("*.json"))
    assert json.loads(receipt.read_text())["image_id"] == IMAGE_ID
    assert len(commands) == 5


@pytest.mark.parametrize("uses_apt", [False, True])
def test_execute_build_refreshes_apt_only_for_images_that_use_it(
    tmp_path: Path, uses_apt: bool
) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    if uses_apt:
        (runtime / "container/Dockerfile").write_text(
            "FROM ubuntu:24.04\nARG APT_REFRESH\nRUN apt-get update && apt-get install -y git\n"
        )
    plan = build_runtime.plan_build(runtime, pins)
    refresh_args: list[str] = []

    def fail_build(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        assert command[:3] == ["sudo", "docker", "build"]
        refresh_args.extend(arg for arg in command if arg.startswith("APT_REFRESH="))
        return 1

    for _ in range(2):
        with pytest.raises(build_runtime.BuildFailed):
            build_runtime.execute_build(
                plan, run=fail_build, prefix=tmp_path / "prefix", revision={"commit": "test"}
            )

    assert len(set(refresh_args)) == len(refresh_args) == (2 if uses_apt else 0)


@pytest.mark.parametrize("change", ["helper", "descriptor", "lock", "new-file", "dockerfile"])
def test_execute_build_refuses_changed_inputs_before_execution(tmp_path: Path, change: str) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    plan = build_runtime.plan_build(runtime, pins)
    target = {
        "helper": runtime / "container/helper.py",
        "descriptor": pins / "runtime.json",
        "lock": pins / "container/versions.lock.json",
        "new-file": runtime / "container/extra.py",
        "dockerfile": runtime / "container/Dockerfile",
    }[change]
    if change == "descriptor":
        target.write_text('{"image":"example:other","engine":"example"}')
    elif change == "lock":
        target.write_text(json.dumps({"base_image": "other/base@sha256:" + "c" * 64}))
    else:
        target.write_text("changed")

    with pytest.raises(ValueError, match="changed"):
        build_runtime.execute_build(
            plan,
            run=lambda command, **kwargs: pytest.fail("Build executed"),
            prefix=tmp_path / "prefix",
        )


def test_execute_build_refuses_tag_replacement_after_build(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        Path(command[command.index("--iidfile") + 1]).write_text(IMAGE_ID)
        return 0

    with pytest.raises(ValueError, match="tag"):
        build_runtime.execute_build(
            build_runtime.plan_build(runtime, pins),
            run=run,
            capture=lambda command: subprocess.CompletedProcess(
                command, 0, "sha256:" + "c" * 64, ""
            ),
            prefix=tmp_path / "prefix",
            revision={"commit": "test"},
        )

    assert not list((tmp_path / "prefix").rglob("*.json"))


def test_execute_build_refuses_installation_overlap_even_before_docker(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    with (prefix / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="busy"):
            build_runtime.execute_build(
                build_runtime.plan_build(runtime, pins),
                run=lambda command, **kwargs: pytest.fail("Build executed"),
                prefix=prefix,
            )


def test_plan_build_rejects_redirected_build_inputs(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    external = tmp_path / "external.py"
    external.write_text("external")
    (runtime / "container/helper.py").unlink()
    (runtime / "container/helper.py").symlink_to(external)

    with pytest.raises(ValueError, match="symlink"):
        build_runtime.plan_build(runtime, pins)


@pytest.mark.parametrize("relative", ["helper.py", "nested", "nested/tool.py"])
def test_execute_build_refuses_permission_drift_before_execution(
    tmp_path: Path, relative: str
) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    nested = runtime / "container/nested"
    nested.mkdir()
    (nested / "tool.py").write_text("tool")
    plan = build_runtime.plan_build(runtime, pins)
    target = runtime / "container" / relative
    target.chmod(target.stat().st_mode ^ 0o100)

    with pytest.raises(ValueError, match="changed"):
        build_runtime.execute_build(
            plan,
            run=lambda command, **kwargs: pytest.fail("Build executed"),
            prefix=tmp_path / "prefix",
        )


@pytest.mark.parametrize("metadata", ["[]", "{", '{"image":123}', '{"image":"test:tag"}'])
def test_plan_build_rejects_invalid_metadata_before_execution(
    tmp_path: Path, metadata: str
) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    (pins / "runtime.json").write_text(metadata)

    with pytest.raises(ValueError, match="runtime"):
        build_runtime.plan_build(runtime, pins)


def test_execute_build_refuses_source_drift_after_build(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    plan = build_runtime.plan_build(runtime, pins)

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        Path(command[command.index("--iidfile") + 1]).write_text(IMAGE_ID)
        (runtime / "container/helper.py").write_text("changed during execution")
        return 0

    with pytest.raises(ValueError, match="changed"):
        build_runtime.execute_build(
            plan,
            run=run,
            capture=lambda command: pytest.fail("Unverified build inspected"),
            prefix=tmp_path / "prefix",
        )

    assert not list((tmp_path / "prefix").rglob("*.json"))


def test_execute_build_preserves_serving_tag_when_build_fails(tmp_path: Path) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    plan = build_runtime.plan_build(runtime, pins)

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        assert command[command.index("--tag") + 1] != plan.image
        return 42

    with pytest.raises(build_runtime.BuildFailed) as failure:
        build_runtime.execute_build(plan, run=run, prefix=tmp_path / "prefix")

    assert failure.value.returncode == 42
    assert not list((tmp_path / "prefix").rglob("*.json"))
