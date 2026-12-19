from dataclasses import dataclass, field
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker import Docker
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
            return Result(0, self.built)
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
    assert len([cmd for cmd in registry.commands if cmd[0] == "build"]) == 1


@pytest.mark.parametrize("fault", ["unknown", "foreign", "multiple", "wrong platform"])
def test_build_preserves_uncertainty_on_unproven_completion(tmp_path: Path, fault: str) -> None:
    registry = Registry()
    match fault:
        case "unknown":
            registry.built = ""
        case "foreign":
            registry.label = "foreign"
        case "multiple":
            registry.built = IMAGE + "\n" + IMAGE
        case "wrong platform":
            registry.platform = "linux/arm64"
    docker = Docker(registry, ENGINE.endpoint)

    with pytest.raises(Problem) as error:
        docker.build(ENGINE, tmp_path, BUNDLE, OP, network=False)

    assert error.value.reason == Reason.UNCERTAIN
    (build,) = [cmd for cmd in registry.commands if cmd[0] == "build"]
    assert "--network=none" in build
