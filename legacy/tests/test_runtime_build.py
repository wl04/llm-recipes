"""Pinned build planning and execution without Docker or GPU access."""

import fcntl
import hashlib
import json
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import build_runtime
import pytest
from launcher import Recipe

IMAGE_ID = "sha256:" + "a" * 64


@pytest.mark.parametrize("missing_only", [True, False])
def test_execute_build_excludes_publication_across_prefixes_for_equivalent_tags(
    tmp_path: Path, missing_only: bool
) -> None:
    runtime, pins = runtime_inputs(tmp_path)
    plan = build_runtime.plan_build(runtime, pins)
    explicit = build_runtime.plan_build(runtime, pins, image="docker.io/library/example:pinned")
    entered = False

    def forbidden(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        pytest.fail("A second publisher must not run Docker")

    def build(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        nonlocal entered
        entered = True
        other_plan = explicit if missing_only else plan
        with pytest.raises(ValueError, match="busy"):
            build_runtime.execute_build(
                other_plan,
                missing_only=not missing_only,
                prefix=tmp_path / "other-prefix",
                run=forbidden,
                capture=capture,
            )
        return 1

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "Error: No such image: example:pinned")

    with pytest.raises(subprocess.CalledProcessError):
        build_runtime.execute_build(
            plan, run=build, capture=capture, missing_only=missing_only, prefix=tmp_path / "prefix"
        )

    assert entered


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
            labels = {value for flag, value in pairwise(command) if flag == "--label"}
            assert labels == {
                f"io.llm-recipes.build-inputs={plan.fingerprint}",
                "io.llm-recipes.build-target=example:pinned",
            }
            assert command[command.index("--tag") + 1].startswith("llm-recipes-build:")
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


@pytest.mark.parametrize(
    ("family", "adapter", "engine"),
    [
        ("strata", "strata", "strata"),
        ("exllamav3-tabbyapi", "tabbyapi", "exllamav3"),
        ("comfyui", "comfyui", "comfyui"),
        ("radiance", "radiance", "radiance"),
    ],
)
@pytest.mark.parametrize("release", ["", "/releases/v1-test"])
def test_resolve_runtime_reads_selected_descriptor_without_catalog(
    tmp_path: Path, family: str, adapter: str, engine: str, release: str
) -> None:
    locator = f"{family}{release}"
    source = tmp_path / "runtimes" / family
    pins = tmp_path / "runtimes" / locator
    pins.mkdir(parents=True)
    (pins / "runtime.json").write_text(
        json.dumps({"adapter": adapter, "engine": engine, "image": "runtime:pinned"})
    )

    runtime = build_runtime.resolve_runtime(tmp_path, locator)

    assert (runtime.family, runtime.locator, runtime.source, runtime.pins) == (
        family,
        locator,
        source,
        pins,
    )
    assert (runtime.adapter, runtime.engine, runtime.image) == (adapter, engine, "runtime:pinned")
    assert runtime.descriptor_path == pins / "runtime.json"
    assert not (tmp_path / "recipes").exists()


@pytest.mark.parametrize("locator", ["../strata", "strata/releases/../runtime.json"])
def test_resolve_runtime_rejects_invalid_locator_before_reading_files(
    tmp_path: Path, locator: str
) -> None:
    with pytest.raises(ValueError, match="invalid runtime identifier"):
        build_runtime.resolve_runtime(tmp_path, locator)


WINNING_ID = "sha256:" + "c" * 64


def test_resolved_runtime_keeps_declared_tag_for_recipe_with_immutable_selection(
    tmp_path: Path,
) -> None:
    locator = "strata/releases/v1-test"
    pins = tmp_path / "runtimes" / locator
    pins.mkdir(parents=True)
    (pins / "runtime.json").write_text(
        json.dumps({"adapter": "strata", "engine": "strata", "image": "runtime:pinned"})
    )
    recipe = Recipe(
        name="selected",
        directory=tmp_path / "recipes/selected",
        runtime=locator,
        runtime_directory=pins,
        adapter="strata",
        engine="strata",
        image=WINNING_ID,
        image_override=WINNING_ID,
        port=8000,
        context=4096,
        draft="off",
        vision="off",
    )

    resolved = build_runtime.ResolvedRuntime.from_recipe(recipe)

    assert (resolved.locator, resolved.pins, resolved.image) == (locator, pins, "runtime:pinned")
    assert recipe.image == WINNING_ID


def inspection(image_id: str, labels: dict[str, str] | None) -> str:
    return json.dumps({"Id": image_id, "Config": {"Labels": labels}})


def managed_inspection(plan: build_runtime.BuildPlan, image_id: str = IMAGE_ID) -> str:
    return inspection(
        image_id,
        {
            "io.llm-recipes.build-inputs": plan.fingerprint,
            "io.llm-recipes.build-target": plan.image,
        },
    )


@pytest.mark.parametrize(
    ("state", "expected_status", "expected_id"),
    [
        ("verified", "available", IMAGE_ID),
        ("missing", "missing", None),
        ("daemon-missing", "missing", None),
        ("different-missing", "inspection-unavailable", None),
        ("unmanaged", "unverified", IMAGE_ID),
        ("wrong-inputs", "conflict", IMAGE_ID),
        ("wrong-target", "conflict", IMAGE_ID),
        ("sudo", "inspection-unavailable", None),
        ("timeout", "inspection-unavailable", None),
        ("malformed", "inspection-unavailable", None),
    ],
)
def test_inspect_pinned_image_distinguishes_absence_provenance_and_failures(
    tmp_path: Path, state: str, expected_status: str, expected_id: str | None
) -> None:
    plan = build_runtime.plan_build(*runtime_inputs(tmp_path))

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        match state:
            case "missing":
                return subprocess.CompletedProcess(
                    command, 1, "", "Error: No such image: example:pinned"
                )
            case "daemon-missing" | "different-missing":
                reference = plan.image if state == "daemon-missing" else "example:pinned-other"
                return subprocess.CompletedProcess(
                    command, 1, "", f"Error response from daemon: No such image: {reference}"
                )
            case "sudo":
                return subprocess.CompletedProcess(command, 1, "", "sudo: a password is required")
            case "timeout":
                raise subprocess.TimeoutExpired(command, 15)
            case "malformed":
                response = json.dumps({"Id": IMAGE_ID, "Config": {}})
            case "unmanaged":
                response = inspection(IMAGE_ID, None)
            case "wrong-inputs":
                response = managed_inspection(plan).replace(plan.fingerprint, "wrong")
            case "wrong-target":
                response = managed_inspection(plan).replace(plan.image, "example:other")
            case _:
                response = managed_inspection(plan)
        return subprocess.CompletedProcess(command, 0, response, "")

    decision = build_runtime.inspect_pinned_image(plan, capture=capture)

    assert (decision.status, decision.image_id) == (expected_status, expected_id)
    assert not (tmp_path / "builds").exists()


def test_inspect_pinned_image_refuses_build_for_missing_selected_id(tmp_path: Path) -> None:
    plan = build_runtime.plan_build(*runtime_inputs(tmp_path))

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        assert command[-1] == WINNING_ID
        return subprocess.CompletedProcess(command, 1, "", f"Error: No such image: {WINNING_ID}")

    decision = build_runtime.inspect_pinned_image(plan, reference=WINNING_ID, capture=capture)

    assert decision.status == "conflict"
    assert decision.image_id is None


@pytest.mark.parametrize(
    ("initial", "before_tag", "after_tag", "expected"),
    [
        ("missing", "missing", "built", "published"),
        ("verified", None, None, "reused"),
        ("missing", "verified", "verified", "reused"),
        ("unmanaged", None, None, "blocked"),
        ("missing", "unmanaged", None, "blocked"),
        ("missing", "unavailable", None, "blocked"),
        ("missing", "missing", "verified", "blocked"),
        ("missing", "missing", "missing", "blocked"),
        ("missing", "verified", "missing", "blocked"),
    ],
)
def test_execute_build_enforces_missing_only_publication_under_guards(
    tmp_path: Path, initial: str, before_tag: str | None, after_tag: str | None, expected: str
) -> None:
    plan = build_runtime.plan_build(*runtime_inputs(tmp_path))
    prefix = tmp_path / "prefix"
    target_inspections = iter(state for state in (initial, before_tag, after_tag) if state)
    events: list[str] = []

    def require_guards_held() -> None:
        for lock in (prefix / ".install.lock", *list((prefix / "locks/images").glob("*.lock"))):
            with lock.open() as descriptor, pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert len(list((prefix / "locks/images").glob("*.lock"))) == 1

    def run(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        require_guards_held()
        if command[2] == "build":
            events.append("build")
            Path(command[command.index("--iidfile") + 1]).write_text(IMAGE_ID)
        else:
            assert command[3:] == ["tag", IMAGE_ID, plan.image]
            assert events[-1] == "inspect:missing"
            events.append("tag")
        return 0

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        require_guards_held()
        if command[3] == "rm":
            assert command[-1].startswith("llm-recipes-build:")
            events.append("cleanup")
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[-1].startswith("llm-recipes-build:"):
            return subprocess.CompletedProcess(command, 0, managed_inspection(plan), "")
        assert command[-1] == plan.image
        state = next(target_inspections)
        events.append(f"inspect:{state}")
        if state == "missing":
            return subprocess.CompletedProcess(
                command, 1, "", f"Error: No such image: {plan.image}"
            )
        if state == "unavailable":
            return subprocess.CompletedProcess(command, 1, "", "permission denied")
        response = (
            inspection(WINNING_ID, {})
            if state == "unmanaged"
            else managed_inspection(plan, WINNING_ID if state == "verified" else IMAGE_ID)
        )
        return subprocess.CompletedProcess(command, 0, response, "")

    def execute() -> dict[str, object]:
        return build_runtime.execute_build(
            plan,
            missing_only=True,
            run=run,
            capture=capture,
            prefix=prefix,
            revision={"commit": "attempt"},
        )

    if expected == "blocked":
        with pytest.raises(ValueError, match="image"):
            execute()
        assert not (prefix / "builds").exists()
    else:
        result = execute()
        reused = expected == "reused"
        assert result["reused"] is reused
        assert result["image_id"] == (WINNING_ID if reused else IMAGE_ID)
        assert result["checkout"] == (None if reused else {"commit": "attempt"})
        receipt = next((prefix / "builds").rglob("*.json"))
        assert json.loads(receipt.read_text())["image_id"] == result["image_id"]
    assert ("build" in events) == (initial == "missing")
    assert ("tag" in events) == (before_tag == "missing")
    assert ("cleanup" in events) == ("build" in events)


def test_execute_build_preserves_original_build_receipt_when_reusing_image(tmp_path: Path) -> None:
    plan = build_runtime.plan_build(*runtime_inputs(tmp_path))
    prefix = tmp_path / "prefix"
    receipts = prefix / "builds" / hashlib.sha256(plan.image.encode()).hexdigest()
    receipts.mkdir(parents=True)
    original = receipts / f"{IMAGE_ID.removeprefix('sha256:')}.json"
    original.write_text(json.dumps({"image_id": IMAGE_ID, "checkout": {"commit": "original"}}))

    def capture(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, managed_inspection(plan), "")

    reused = build_runtime.execute_build(plan, missing_only=True, capture=capture, prefix=prefix)

    assert json.loads(original.read_text())["checkout"] == {"commit": "original"}
    observation = next(receipts.glob("*-reuse.json"))
    assert json.loads(observation.read_text()) == reused
    assert reused["checkout"] is None


@pytest.mark.parametrize(
    ("family", "recipe", "status"),
    [("comfyui", "comfyui", 0), ("comfyui", "missing", 1), ("strata", "comfyui", 2)],
)
def test_build_recipe_validates_only_requested_manifest_when_other_recipes_are_malformed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    family: str,
    recipe: str,
    status: int,
) -> None:
    source = build_runtime.ROOT
    shutil.copytree(source / "runtimes/comfyui", tmp_path / "runtimes/comfyui")
    shutil.copytree(source / "recipes/comfyui/config", tmp_path / "recipes/comfyui/config")
    wrong_family = tmp_path / "runtimes/strata/runtime.json"
    malformed = tmp_path / "recipes/archived/config/launch.json"
    for path in (wrong_family, malformed):
        path.parent.mkdir(parents=True)
        path.write_text("invalid")
    monkeypatch.setattr(build_runtime, "ROOT", tmp_path)
    execute = Mock(return_value={"image_id": IMAGE_ID})
    monkeypatch.setattr(build_runtime, "execute_build", execute)

    if status == 0:
        assert build_runtime.main([family, "--recipe", recipe]) == status
        approved_plan = execute.call_args.args[0]
        assert approved_plan.runtime == tmp_path / "runtimes/comfyui"
        assert json.loads(capsys.readouterr().out) == {"image_id": IMAGE_ID}
    else:
        with pytest.raises(SystemExit) as error:
            build_runtime.main([family, "--recipe", recipe])
        assert error.value.code == status
        diagnostic = capsys.readouterr().err
        assert ("missing" if status == 1 else "must select the requested runtime") in diagnostic
        execute.assert_not_called()
