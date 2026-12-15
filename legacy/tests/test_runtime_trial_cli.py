import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import comfyui_smoke
import install
import launch
import launcher
import model_smoke
import pytest
import runtime_build_jobs as jobs
import runtime_trial_cli
import upgrade_runtime
import upgrade_strata
from comfyui_upgrade import DEPENDENCY_FILES
from docker_endpoint import DockerEngine
from doctor import Finding
from launcher import Recipe, discover_recipes
from runtime_build_plan import plan_exact_build, plan_latest_build
from runtime_trial_status import inspect_trial_handoff
from test_docker_bindings import IDENTITY, FakeMountObserver, bind
from test_runtime_build_jobs import IMAGE_ID, DockerBuild
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from trial_process import run_trial_process

BASE_IMAGE = "sha256:" + "b" * 64
EXL3_RECIPE = "tabbyapi-qwen3.8-27b-exl3"
HISTORICAL_STRATA_RECIPE = "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"
PROJECTOR_BYTES = b"converted projector"
COMFY_RELEASE = "v0.46.0-rocm10.2.0-torch2.15.0"


def recipe_fingerprint(recipe: Recipe, _: Path) -> str:
    return hashlib.sha256(recipe.name.encode()).hexdigest()


ORIGINAL_INSPECT_RESULT = jobs._inspect_result
ORIGINAL_TRIAL_OUTPUT = upgrade_strata.output
RECIPES = (
    "strata-qwen3.8-flash-next-ista-iq3-xxs",
    "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs",
)


@dataclass(frozen=True)
class InstalledCandidate:
    source: Path
    prefix: Path
    models: Path
    result: jobs.BuildJob
    verification: Mock

    def command(self, recipe: str, action: str, **overrides: str) -> list[str]:
        scope = {
            "source": str(self.source),
            "prefix": str(self.prefix),
            "candidate": "default",
            "job": self.result.identifier,
            "recipe": recipe,
            "models": str(self.models),
            **overrides,
        }
        return [
            "runtime-trial",
            *(part for name, value in scope.items() for part in (f"--{name}", value)),
            action,
        ]

    def states(self, family: str = "strata") -> dict[str, dict[str, object]]:
        return {
            next(iter(state["model_locks"])): state
            for path in (self.source / ".git" / f"{family}-trials").glob("*.json")
            if (state := json.loads(path.read_text()))
        }


def make_tiny_candidate_lock(path: Path, scenario: str) -> None:
    lock = json.loads(path.read_text())

    def checksum(payload: bytes, *, git_blob: bool = False) -> dict[str, int | str]:
        if git_blob:
            digest = hashlib.new(
                "sha1", f"blob {len(payload)}\0".encode() + payload, usedforsecurity=False
            ).hexdigest()
            return {"size_bytes": len(payload), "git_blob_sha1": digest}
        return {"size_bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}

    if scenario == "strata-tiny":
        for item in lock["files"]:
            item.update(checksum(item["path"].encode()))
        lock["projector"].update(checksum(PROJECTOR_BYTES))
    elif scenario.startswith("exl3"):
        for kind in ("target", "draft"):
            for name, item in lock[kind]["inventory"].items():
                lock[kind]["inventory"][name] = checksum(
                    name.encode(), git_blob="git_blob_sha1" in item
                )
        if scenario == "exl3-no-draft":
            launch = path.with_name("launch.json")
            settings = json.loads(launch.read_text())
            settings["draft"] = "off"
            launch.write_text(json.dumps(settings))
    elif scenario == "comfyui-tiny":
        lock.update(checksum(lock["filename"].encode()))
    path.write_text(json.dumps(lock))


@pytest.fixture
def candidate(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> InstalledCandidate:
    source = runtime_checkout
    prefix = source.parent / "nondefault install"
    models = source.parent / "different models"
    scenario = getattr(request, "param", "installed")
    comfyui = scenario.startswith("comfyui")
    exl3 = scenario.startswith("exl3")
    recipes = ("comfyui",) if comfyui else (EXL3_RECIPE,) if exl3 else RECIPES
    if scenario == "strata-tiny":
        recipes = (*recipes, HISTORICAL_STRATA_RECIPE)
    for name in recipes:
        relative = Path("recipes") / name / "config"
        shutil.copytree(launch.ROOT / relative, source / relative)
        if scenario in {"strata-tiny", "exl3", "exl3-no-draft", "comfyui-tiny"}:
            make_tiny_candidate_lock(source / relative / "models.lock.json", scenario)
    for entry in ("assets", "scripts", "templates"):
        shutil.copytree(launch.ROOT / entry, source / entry, ignore=install.IGNORED_DIRECTORIES)
    git = ["git", "-C", str(source)]
    subprocess.run([*git, "config", "user.name", "Test"], check=True)
    subprocess.run([*git, "config", "user.email", "test@example.com"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "launcher and recipes"], check=True)
    monkeypatch.setenv("HOME", str(source.parent))
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(source.parent / "unexpected prefix"))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(source.parent / "unexpected models"))
    install_after_build = scenario == "checkout-only"
    if scenario not in {"checkout-only", "before-first-install"}:
        assert install.install(source, prefix, force=True, with_dependencies=False) == 0
    models.mkdir()
    if comfyui:
        pins = source / "runtimes/comfyui"
        dependencies = {name: (pins / "container" / name).read_text() for name in DEPENDENCY_FILES}
        versions = json.loads((pins / "container/versions.lock.json").read_text())
        versions["requirements_input_sha256"] = hashlib.sha256(
            dependencies["requirements.in"].encode()
        ).hexdigest()
        resolver = Mock(
            return_value=(
                COMFY_RELEASE,
                versions,
                json.loads((pins / "runtime.json").read_text()),
                dependencies,
                (),
            )
        )
        monkeypatch.setattr(upgrade_runtime, "resolve_latest_runtime", resolver)
        plan = plan_latest_build(source, prefix, "comfyui", "default")
        resolver.side_effect = AssertionError("must not resolve again")
    elif exl3:
        plan = plan_exact_build(source, prefix, "exllamav3-tabbyapi", "v1.6.6-tabby-8f92fac5")
    else:
        plan = plan_exact_build(source, prefix, "strata", "default")
    scope = jobs.BuildScope(source, prefix)
    approved = jobs.approve_runtime_build(plan)
    docker = DockerBuild()
    result = jobs.run_runtime_build(
        scope, approved.identifier, run=docker.run, capture=docker.capture
    )
    if install_after_build:
        assert install.install(source, prefix, force=True, with_dependencies=False) == 0
    monkeypatch.setattr(
        jobs,
        "_inspect_result",
        lambda image, job, _: ORIGINAL_INSPECT_RESULT(image, job, docker.capture),
    )
    monkeypatch.setattr(
        launch, "ROOT", source if scenario == "before-first-install" else prefix / "app"
    )
    monkeypatch.setattr(runtime_trial_cli, "refresh_sudo_ticket", Mock())
    monkeypatch.chdir(models)
    monkeypatch.setattr(
        upgrade_runtime, "resolve", Mock(side_effect=AssertionError("must not resolve"))
    )
    monkeypatch.setattr(
        upgrade_strata,
        "build_or_check",
        Mock(side_effect=AssertionError("must not build or look up a tag")),
    )
    monkeypatch.setattr(upgrade_strata, "gpu_groups", list)
    trial_output = upgrade_strata.output

    def output(*command: str, cwd: Path | None = None) -> str:
        if command[0] == "git":
            return trial_output(*command, cwd=cwd)
        assert command[:3] == ("sudo", "docker", "run")
        assert IMAGE_ID in command
        if command[-1] == "/opt/build/versions.lock.json":
            if "sha256sum" in command:
                return hashlib.sha256(plan.versions).hexdigest() + "  versions.lock.json"
            return plan.versions.decode()
        assert command[-1] == "--version"
        return "Python 3.14.0"

    def run(
        command: list[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> None:
        if command[0] == "git":
            run_trial_process(command, cwd=cwd, env=env)
            return
        assert command[:3] == ["sudo", "docker", "run"]
        assert IMAGE_ID in command

    monkeypatch.setattr(upgrade_strata, "output", output)
    monkeypatch.setattr(upgrade_strata, "run_trial_process", run)
    monkeypatch.setattr(upgrade_runtime, "prepare_models", Mock())
    monkeypatch.setattr(model_smoke, "fingerprint", recipe_fingerprint)

    def smoke(recipe: Recipe, data_root: Path, image: str, logs: Path) -> None:
        assert data_root == models
        assert image == IMAGE_ID
        assert logs.is_relative_to(models)
        if recipe.name == RECIPES[1]:
            raise ValueError("candidate failed to generate for second model")

    verification = Mock(side_effect=smoke)
    monkeypatch.setattr(model_smoke, "run", verification)
    if comfyui:
        monkeypatch.setattr(comfyui_smoke, "check_gpu_idle", Mock())
        monkeypatch.setattr(comfyui_smoke, "fingerprint", recipe_fingerprint)

        def comfyui_run(
            recipe: Recipe, data_root: Path, image: str, key: str, *, inputs_sha256: str
        ) -> Path:
            assert data_root == models
            assert image == IMAGE_ID
            receipt = data_root / "comfyui-trials" / key / recipe.name / "attempt/acceptance.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text(
                json.dumps(
                    {
                        "image_id": image,
                        "inputs_sha256": inputs_sha256,
                        "recreation_verified": True,
                    }
                )
            )
            return receipt

        monkeypatch.setattr(comfyui_smoke, "run", comfyui_run)
    return InstalledCandidate(source, prefix, models, result, verification)


def test_build_runtime_prints_executable_handoff_for_nondefault_install(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    assert (
        launch.main(
            [
                "build-runtime",
                "--source",
                str(candidate.source),
                "--prefix",
                str(candidate.prefix),
                "status",
                candidate.result.identifier,
            ]
        )
        == 0
    )

    output = capsys.readouterr()
    assert json.loads(output.out)["image_id"] == IMAGE_ID
    executable = candidate.prefix / "bin/llm-recipes"
    command = next(shlex.split(line) for line in output.err.splitlines() if "runtime-trial" in line)
    assert command[0] == str(executable)
    command[command.index("--recipe") + 1] = RECIPES[0]
    command[command.index("--models") + 1] = str(candidate.models)
    assert command[1:] == candidate.command(RECIPES[0], "attach")
    assert subprocess.run(
        [command[0], "runtime-trial", "--help"], capture_output=True, check=True
    ).stdout


@pytest.mark.parametrize("candidate", ["before-first-install"], indirect=True)
def test_build_runtime_prints_scoped_status_retry_before_first_install(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    status = [
        "build-runtime",
        "--source",
        str(candidate.source),
        "--prefix",
        str(candidate.prefix),
        "status",
        candidate.result.identifier,
    ]
    capsys.readouterr()

    assert launch.main(status) == 0

    output = capsys.readouterr()
    assert json.loads(output.out)["image_id"] == IMAGE_ID
    assert "Install the approved source checkout" in output.err
    retry = next(shlex.split(line) for line in output.err.splitlines() if "build-runtime" in line)
    assert retry == [str(candidate.prefix / "bin/llm-recipes"), *status]
    assert (
        install.install(candidate.source, candidate.prefix, force=True, with_dependencies=False)
        == 0
    )
    result = subprocess.run(retry, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["image_id"] == IMAGE_ID
    assert "runtime-trial" in result.stderr


@pytest.mark.parametrize("accepts_credentials", [True, False])
def test_attach_authenticates_once_before_inspection_when_sudo_ticket_is_missing(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, accepts_credentials: bool
) -> None:
    authenticated = False
    inspect_result = jobs._inspect_result

    def authenticate() -> None:
        nonlocal authenticated
        if not accepts_credentials:
            raise ValueError("sudo credentials were not accepted")
        authenticated = True

    def inspect_with_ticket(image: str, job: jobs.BuildJob, capture: jobs.DockerCapture) -> None:
        if not authenticated:
            raise subprocess.CalledProcessError(
                1,
                ["sudo", "-n", "docker", "image", "inspect", image],
                stderr="a password is required",
            )
        inspect_result(image, job, capture)

    refresh = Mock(side_effect=authenticate)
    inspect = Mock(side_effect=inspect_with_ticket)
    monkeypatch.setattr(runtime_trial_cli, "refresh_sudo_ticket", refresh)
    monkeypatch.setattr(jobs, "_inspect_result", inspect)

    assert launch.main(candidate.command(RECIPES[0], "attach")) == int(not accepts_credentials)

    refresh.assert_called_once_with()
    if accepts_credentials:
        assert inspect.call_count == candidate.verification.call_count == 1
    else:
        inspect.assert_not_called()
        candidate.verification.assert_not_called()
        assert not candidate.states()


@pytest.fixture
def sudo_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    sentinel = tmp_path / "sudo"
    responses = tmp_path / "sudo-responses.json"
    calls = tmp_path / "sudo-calls.jsonl"
    responses.write_text("[]")
    sentinel.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        f"with Path({str(calls)!r}).open('a') as log:\n"
        "    print(json.dumps(argv), file=log)\n"
        f"assert os.getsid(0) == {os.getsid(0)}, 'lost the calling session'\n"
        f"for prefix, stdout, status in json.loads(Path({str(responses)!r}).read_text()):\n"
        "    if argv == prefix or (prefix[-1] == 'create' and argv[:len(prefix)] == prefix):\n"
        "        print(stdout)\n"
        "        sys.exit(status)\n"
        "sys.exit('Unexpected sudo argv: ' + repr(argv))\n"
    )
    sentinel.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return responses, calls


@pytest.mark.parametrize("action", ["attach", "resume", "adopt", "rollback"])
def test_runtime_trial_rejects_missing_credentials_before_mutation_in_noninteractive_mode(
    candidate: InstalledCandidate,
    sudo_sentinel: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    responses, calls = sudo_sentinel
    responses.write_text(json.dumps([(["-n", "-v"], "", 1)]))
    monkeypatch.setattr(runtime_trial_cli, "refresh_sudo_ticket", launcher.refresh_sudo_ticket)
    command = candidate.command(RECIPES[0], action)
    command.insert(-1, "--non-interactive")

    assert launch.main(command) == 1

    assert [json.loads(line) for line in calls.read_text().splitlines()] == [["-n", "-v"]]
    assert "authenticate" in capsys.readouterr().err
    assert not candidate.states()
    assert not list(candidate.source.parent.glob(f"{candidate.source.name}-strata-v0-build-*"))
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("candidate", ["installed", "comfyui"], indirect=True)
@pytest.mark.parametrize("noninteractive", [True, False])
def test_attach_preserves_exact_image_check_argv_with_selected_auth_policy(
    candidate: InstalledCandidate,
    sudo_sentinel: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    noninteractive: bool,
) -> None:
    responses, calls = sudo_sentinel
    monkeypatch.setattr(runtime_trial_cli, "refresh_sudo_ticket", launcher.refresh_sudo_ticket)
    monkeypatch.setattr(jobs, "_inspect_result", ORIGINAL_INSPECT_RESULT)
    monkeypatch.setattr(upgrade_strata, "output", ORIGINAL_TRIAL_OUTPUT)
    monkeypatch.setattr(upgrade_strata, "run_trial_process", run_trial_process)
    plan, job = jobs.read_successful_runtime_build(
        jobs.BuildScope(candidate.source, candidate.prefix), candidate.result.identifier
    )
    comfyui = plan.family == "comfyui"
    name = "comfyui" if comfyui else RECIPES[0]
    auth = ["-n"] if noninteractive else []
    docker = [*auth, "docker"]
    lock = plan.versions.decode()
    if comfyui:
        lock = hashlib.sha256(plan.versions).hexdigest() + "  versions.lock.json"
    inspect_argv = ["-n", "docker", "image", "inspect", IMAGE_ID]
    embedded_argv = [
        *docker, "run", "--rm", "--pull=never", "--network=none", "--entrypoint",
        "sha256sum" if comfyui else "cat", IMAGE_ID, "/opt/build/versions.lock.json",
    ]  # fmt: skip
    probe_argv = [
        *docker,
        "run",
        "--rm",
        "--pull=never",
        "--device=/dev/kfd",
        "--device=/dev/dri",
        IMAGE_ID,
    ]
    version_argv = [
        *docker, "run", "--rm", "--pull=never", "--network=none", "--entrypoint", "python3",
        IMAGE_ID, "--version",
    ]  # fmt: skip
    inspection = json.dumps([{"Id": IMAGE_ID, "Config": {"Labels": jobs._labels(job)}}])
    expected = [
        ([*auth, "-v"], "", 0),
        (inspect_argv, inspection, 0),
        (embedded_argv, lock, 0),
        (probe_argv, "", 0),
        (version_argv, "Python 3.14.0", 0),
    ]
    responses.write_text(json.dumps(expected))
    command = candidate.command(name, "attach", candidate=plan.release)
    if noninteractive:
        command.insert(-1, "--non-interactive")

    assert launch.main(command) == 0

    assert [json.loads(line) for line in calls.read_text().splitlines()] == [
        argv for argv, _, _ in expected
    ]
    assert "model_smoke" in candidate.states(plan.family)[name]


def test_resume_invalidates_smoke_when_sudo_expires_during_noninteractive_verification(
    candidate: InstalledCandidate,
    sudo_sentinel: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses, calls = sudo_sentinel
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    assert "model_smoke" in candidate.states()[RECIPES[0]]
    monkeypatch.setattr(upgrade_strata, "output", ORIGINAL_TRIAL_OUTPUT)
    embedded = [
        "-n", "docker", "run", "--rm", "--pull=never", "--network=none", "--entrypoint", "cat",
        IMAGE_ID, "/opt/build/versions.lock.json",
    ]  # fmt: skip
    responses.write_text(json.dumps([(["-n", "-v"], "", 0), (embedded, "", 1)]))
    command = candidate.command(RECIPES[0], "resume")
    command.insert(-1, "--non-interactive")

    assert launch.main(command) == 1

    assert [json.loads(line) for line in calls.read_text().splitlines()] == [["-n", "-v"], embedded]
    assert "model_smoke" not in candidate.states()[RECIPES[0]]
    candidate.verification.assert_called_once()


def test_adopt_does_not_publish_when_sudo_expires_during_noninteractive_readiness_check(
    candidate: InstalledCandidate,
    sudo_sentinel: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses, calls = sudo_sentinel
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    app = candidate.prefix / "app"
    original = discover_recipes(app / "recipes", name=RECIPES[0], prefix=candidate.prefix)[
        RECIPES[0]
    ]
    monkeypatch.setattr(upgrade_strata, "output", ORIGINAL_TRIAL_OUTPUT)
    monkeypatch.setattr(
        upgrade_strata, "check_prepared", Mock(return_value=Finding("", "PASS", ""))
    )
    predecessor = ["-n", "docker", "image", "inspect", "--format", "{{.Id}}", original.image]
    readiness = [
        "-n", "docker", "run", "--pull=never", "--rm", "--network=none", "--entrypoint", "cat",
        IMAGE_ID, "/opt/build/versions.lock.json",
    ]  # fmt: skip
    responses.write_text(
        json.dumps([(["-n", "-v"], "", 0), (predecessor, BASE_IMAGE, 0), (readiness, "", 1)])
    )
    command = candidate.command(RECIPES[0], "adopt")
    command.insert(-1, "--non-interactive")

    assert launch.main(command) == 1

    assert [json.loads(line) for line in calls.read_text().splitlines()] == [
        ["-n", "-v"],
        predecessor,
        readiness,
    ]
    assert (
        discover_recipes(app / "recipes", name=RECIPES[0], prefix=candidate.prefix)[RECIPES[0]]
        == original
    )
    assert "model_smoke" in candidate.states()[RECIPES[0]]


def test_adopt_refuses_a_data_root_replaced_before_acquiring_its_guard(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lifecycle_locks import data_guard, data_root_identity
    from runtime_build_plan import review_trial_installation
    from runtime_selection import selection_path

    recipe = RECIPES[0]
    assert launch.main(candidate.command(recipe, "attach")) == 0
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, job = jobs.read_runtime_build(scope, candidate.result.identifier)
    assert job.attempt is not None
    stamp = review_trial_installation(plan).stamp
    root = candidate.models
    identity = data_root_identity(root)

    def replace_root(
        models: Path, *, exclusive: bool, expected_identity: tuple[int, int] | None = None
    ) -> AbstractContextManager[int]:
        assert models == root
        root.rename(root.with_name("retired-models"))
        root.mkdir()
        return data_guard(models, exclusive=exclusive, expected_identity=expected_identity)

    monkeypatch.setattr(upgrade_strata, "data_guard", replace_root)
    command = candidate.command(recipe, "adopt")
    command[-1:-1] = ["--adoption-scope", job.attempt, stamp, *map(str, identity)]

    assert launch.main(command) == 1

    assert "Data directory changed" in capsys.readouterr().err
    assert not selection_path(candidate.prefix, recipe).exists()


def test_upgrade_local_uses_noninteractive_docker_through_shell_writer(
    tmp_path: Path, sudo_sentinel: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    responses, calls = sudo_sentinel
    root = launch.ROOT
    recipe = root / "recipes/tabbyapi-qwen3.8-27b-exl3"
    wrapper = root / "runtimes/exllamav3-tabbyapi/scripts/prepare-models.sh"
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    monkeypatch.setenv("LLM_RECIPES_RUNTIME_IMAGE", IMAGE_ID)
    monkeypatch.setenv("LLM_RECIPES_PYTHON", sys.executable)
    endpoint = "unix:///sentinel.sock"
    docker = ["-n", "docker", "--host", endpoint]
    identity = "c" * 64
    context = ["-n", "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
    daemon = [*docker, "info", "--format", "{{.ID}}"]
    create = [*docker, "create"]
    start = [*docker, "container", "start", "--attach", identity]
    listed = [
        *docker, "container", "ls", "--all", "--no-trunc", "--format",
        '{{.ID}}\t{{.Names}}\t{{.Label "io.llm-recipes.operation"}}',
    ]  # fmt: skip
    responses.write_text(
        json.dumps(
            [
                (context, endpoint, 0),
                (daemon, "fake-daemon", 0),
                (create, identity, 0),
                (start, "", 0),
                (listed, "", 0),
            ]
        )
    )

    result = subprocess.run(
        [
            "bash",
            wrapper,
            recipe,
            "upgrade-local",
            models,
            "--no-draft",
            "--verify",
            "--non-interactive",
        ],
        check=False,
    )

    assert result.returncode == 0
    executed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert executed[:2] == [context, daemon]
    assert executed[2][: len(create)] == create
    assert "--network=none" in executed[2]
    assert "--pull=never" in executed[2]
    assert executed[2][-10:] == [
        IMAGE_ID, "python3", "/runtime/scripts/prepare_models.py", "--recipe",
        f"/recipes/{recipe.name}", "upgrade-local", "--donor", "base", "--verify", "--no-draft",
    ]  # fmt: skip
    assert executed[3:] == [daemon, start, daemon, listed, daemon]


def test_strata_local_preparation_uses_noninteractive_docker_through_writer(
    tmp_path: Path, sudo_sentinel: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    responses, calls = sudo_sentinel
    root = launch.ROOT
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    context = ["-n", "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
    endpoint = "unix:///sentinel.sock"
    daemon = ["-n", "docker", "--host", endpoint, "info", "--format", "{{.ID}}"]
    responses.write_text(json.dumps([(context, endpoint, 0), (daemon, "", 7)]))

    result = subprocess.run(
        [
            sys.executable,
            root / "runtimes/strata/scripts/prepare_models.py",
            "--recipe",
            root / "recipes" / RECIPES[0],
            "--models",
            models,
            "--local-only",
            "--runtime-image",
            IMAGE_ID,
            "--non-interactive",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 7, result.stderr
    assert [json.loads(line) for line in calls.read_text().splitlines()] == [context, daemon]


def test_verify_existing_image_requires_new_smoke_after_launcher_upgrade(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = RECIPES[0]
    assert launch.main(candidate.command(recipe, "attach")) == 0
    records = candidate.source / ".git/strata-trials"
    (old_record,) = records.glob("*.json")
    previous_evidence = old_record.read_bytes()
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan_file = scope.job_directory(candidate.result.identifier) / "plan.json"
    previous_plan = plan_file.read_bytes()
    dockerfile = candidate.source / "runtimes/strata/container/Dockerfile"
    dockerfile.write_text(dockerfile.read_text() + "\n# Later build inputs\n")
    subprocess.run(
        ["git", "-C", str(candidate.source), "commit", "-qam", "update runtime build inputs"],
        check=True,
    )
    assert (
        install.install(candidate.source, candidate.prefix, force=True, with_dependencies=False)
        == 0
    )
    stamp = candidate.prefix / "app/VERSION"
    approval = {"verification-stamp": hashlib.sha256(stamp.read_bytes()).hexdigest()}
    failed_smoke = Mock(side_effect=ValueError("fresh smoke failed"))
    monkeypatch.setattr(model_smoke, "run", failed_smoke)

    assert launch.main(candidate.command(recipe, "adopt", **approval)) == 1
    assert launch.main(candidate.command(recipe, "attach", **approval)) == 1

    failed_smoke.assert_called_once()
    assert failed_smoke.call_args.args[2] == IMAGE_ID
    (new_record,) = set(records.glob("*.json")) - {old_record}
    assert "model_smoke" not in json.loads(new_record.read_bytes())
    assert old_record.read_bytes() == previous_evidence
    assert plan_file.read_bytes() == previous_plan
    assert launch.main(candidate.command(recipe, "adopt", **approval)) == 1
    monkeypatch.setattr(model_smoke, "run", candidate.verification)
    assert launch.main(candidate.command(recipe, "resume", **approval)) == 0
    assert json.loads(new_record.read_bytes())["model_smoke"]["image_id"] == IMAGE_ID
    catalog = candidate.prefix / "app/recipes"
    assert discover_recipes(catalog, name=recipe, prefix=candidate.prefix)[recipe].image != IMAGE_ID
    predecessor = discover_recipes(catalog, name=recipe, prefix=candidate.prefix)[recipe].image
    output = upgrade_strata.output

    def query(*command: str, cwd: Path | None = None) -> str:
        if command[:4] == ("sudo", "docker", "image", "inspect"):
            assert command[-1] == predecessor
            return BASE_IMAGE
        return output(*command, cwd=cwd)

    monkeypatch.setattr(upgrade_strata, "output", query)
    monkeypatch.setattr(upgrade_strata, "check_ready_recipe", Mock())
    assert launch.main(candidate.command(recipe, "adopt", **approval)) == 0
    assert discover_recipes(catalog, name=recipe, prefix=candidate.prefix)[recipe].image == IMAGE_ID


def test_verify_existing_image_rejects_a_redirected_reviewed_data_root(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    app = candidate.prefix / "app"
    stamp = app / "VERSION"
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    root = candidate.models
    report = inspect_trial_handoff(app, scope, candidate.result.identifier, RECIPES[0], root)
    command = report.verify_command
    assert command is not None
    replacement = root.with_name("replacement models")
    root.rename(replacement)
    root.symlink_to(replacement, target_is_directory=True)

    assert launch.main(list(command[1:])) == 1

    assert "Reviewed data root is no longer canonical" in capsys.readouterr().err
    assert candidate.states() == {}
    candidate.verification.assert_not_called()


def test_verify_existing_image_rejects_a_stale_review_before_creating_a_trial(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    stamp = candidate.prefix / "app/VERSION"
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    approval = {"verification-stamp": hashlib.sha256(stamp.read_bytes()).hexdigest()}
    stamp.write_bytes(stamp.read_bytes() + b"\n")

    assert launch.main(candidate.command(RECIPES[0], "attach", **approval)) == 1

    assert "Installation changed since verification was reviewed" in capsys.readouterr().err
    assert candidate.states() == {}
    candidate.verification.assert_not_called()


def test_attach_records_independent_acceptance_when_consumers_diverge(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    assert launch.main(candidate.command(RECIPES[1], "attach")) == 1

    failed = capsys.readouterr().err
    assert "candidate failed to generate for second model" in failed
    first, second = (candidate.states()[name] for name in RECIPES)
    assert first["candidate"] != second["candidate"]
    assert first["image_id"] == second["image_id"] == IMAGE_ID
    assert first["model_smoke"] == {
        "image_id": IMAGE_ID,
        "recipes": {RECIPES[0]: hashlib.sha256(RECIPES[0].encode()).hexdigest()},
    }
    assert "model_smoke" not in second
    assert not (candidate.prefix / "selections").exists()


@pytest.mark.parametrize(
    "change", ["models", "candidate", "features", "installed features", "registry", "closure"]
)
def test_resume_rejects_changed_scope_without_using_cached_acceptance(
    candidate: InstalledCandidate, change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    state = candidate.states()[RECIPES[0]]
    other_root = candidate.models.with_name("other data")
    other_root.mkdir()
    overrides = {}
    if change == "models":
        overrides["models"] = str(other_root)
    elif change == "candidate":
        overrides["candidate"] = "v0.2.18"
    elif change in {"features", "installed features"}:
        root = Path(str(state["candidate"])) if change == "features" else candidate.prefix / "app"
        manifest = root / "recipes" / RECIPES[0] / "config/launch.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "vision": "on"}))
    elif change == "registry":
        stamp = candidate.prefix / "app/VERSION"
        stamp.write_text(
            json.dumps({**json.loads(stamp.read_text()), "trial_registry": str(other_root)})
        )
    else:
        dockerfile = candidate.source / "runtimes/strata/container/Dockerfile"
        dockerfile.write_text(dockerfile.read_text() + "\n# changed\n")

    assert launch.main(candidate.command(RECIPES[0], "resume", **overrides)) == 1
    assert "runtime-trial:" in capsys.readouterr().err
    assert candidate.verification.call_count == 1


def interrupt_attach(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, *, after_writes: int
) -> dict[str, object]:
    save = upgrade_strata.save_trial_file
    written = 0

    def fail_during_staging(
        path: Path, value: object, *, scratch: Path, original: bytes | None
    ) -> None:
        nonlocal written
        assert candidate.states()[RECIPES[0]]["candidate"] is not None
        if written == after_writes:
            raise OSError("interrupted candidate staging")
        save(path, value, scratch=scratch, original=original)
        written += 1

    with monkeypatch.context() as patch:
        patch.setattr(upgrade_strata, "save_trial_file", fail_during_staging)
        assert launch.main(candidate.command(RECIPES[0], "attach")) == 1
    candidate.verification.assert_not_called()
    return candidate.states()[RECIPES[0]]


@pytest.mark.parametrize("after_writes", [0, 2])
def test_resume_finishes_saved_staging_when_attach_writes_are_interrupted(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, after_writes: int
) -> None:
    state = interrupt_attach(candidate, monkeypatch, after_writes=after_writes)
    files = state["files"]
    assert isinstance(files, dict)
    worktree = Path(str(state["candidate"]))
    (lock,) = (worktree / name for name in files if name.endswith("/versions.lock.json"))
    assert not lock.exists()

    assert launch.main(candidate.command(RECIPES[0], "resume")) == 0

    assert lock.read_text() == files[str(lock.relative_to(worktree))]
    candidate.verification.assert_called_once()
    assert "model_smoke" in candidate.states()[RECIPES[0]]


@pytest.mark.parametrize(
    ("target", "published", "retry_action"),
    [
        ("record", False, "attach"),
        ("record", True, "resume"),
        ("launch.json", False, "resume"),
        ("runtime.json", False, "resume"),
        ("runtime.json", True, "resume"),
    ],
)
def test_trial_retries_with_the_printed_action_when_rename_is_interrupted(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    published: bool,
    retry_action: str,
) -> None:
    rename = os.replace
    attempted: dict[Path, tuple[Path, bytes]] = {}

    def interrupt_rename(source: str | Path, destination: str | Path) -> None:
        dest = Path(destination)
        if dest.name == target or (
            target == "record" and dest.parent.name == "strata-trials" and dest.suffix == ".json"
        ):
            scratch = Path(source)
            contents = scratch.read_bytes()
            assert json.loads(contents)
            assert scratch.stat().st_dev == dest.parent.stat().st_dev
            attempted[scratch] = (dest, contents)
            if published:
                rename(source, dest)
            raise OSError("interrupted at publication")
        rename(source, dest)

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_rename)
        assert launch.main(candidate.command(RECIPES[0], "attach")) == 1
    candidate.verification.assert_not_called()
    assert bool(candidate.states()) == (retry_action == "resume")
    output = capsys.readouterr().err
    assert "interrupted at publication" in output
    (retry,) = (shlex.split(line) for line in output.splitlines() if " runtime-trial " in line)
    assert retry == [
        str(candidate.prefix / "bin/llm-recipes"),
        *candidate.command(RECIPES[0], retry_action),
    ]
    ((scratch, (dest, contents)),) = attempted.items()
    (worktree,) = candidate.source.parent.glob(f"{candidate.source.name}-strata-*")
    assert not scratch.is_relative_to(worktree)
    if published:
        assert dest.read_bytes() == contents
        assert not scratch.exists()
    else:
        if target == "launch.json":
            assert dest.read_bytes() == (candidate.source / dest.relative_to(worktree)).read_bytes()
        else:
            assert not dest.exists()
        # A hard stop cannot run the temporary-file context manager's cleanup.
        scratch.write_bytes(contents)

    assert launch.main(retry[1:]) == 0

    candidate.verification.assert_called_once()
    assert "model_smoke" in candidate.states()[RECIPES[0]]
    if not published:
        assert scratch.read_bytes() == contents


@pytest.mark.parametrize("conflict", ["manifest", "descriptor", "saved-scope", "unknown-scratch"])
def test_resume_does_not_publish_missing_files_when_interrupted_staging_conflicts(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    state = interrupt_attach(candidate, monkeypatch, after_writes=0)
    worktree = Path(str(state["candidate"]))
    files = state["files"]
    assert isinstance(files, dict)
    if conflict == "saved-scope":
        (record,) = (candidate.source / ".git/strata-trials").glob("*.json")
        changed = json.dumps({**state, "models": str(candidate.models.parent)})
    elif conflict == "unknown-scratch":
        record = worktree / upgrade_strata.manifest_path(RECIPES[0]).with_name("launch.json.tmp")
        changed = "user-owned file that resembles scratch"
    else:
        suffix = "/launch.json" if conflict == "manifest" else "/runtime.json"
        (record,) = (worktree / name for name in files if name.endswith(suffix))
        changed = '{"edited": true}\n'
        record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(changed)
    generated = [worktree / name for name in files]
    before_resume = {path: path.read_bytes() for path in generated if path.exists()}

    assert launch.main(candidate.command(RECIPES[0], "resume")) == 1

    assert {path: path.read_bytes() for path in generated if path.exists()} == before_resume
    assert record.read_text() == changed
    candidate.verification.assert_not_called()


def test_resume_rechecks_image_and_model_when_scope_is_unchanged(
    candidate: InstalledCandidate,
) -> None:
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0

    assert launch.main(candidate.command(RECIPES[0], "resume")) == 0

    assert candidate.verification.call_count == 2


@pytest.mark.parametrize("action", ["attach", "resume", "adopt"])
def test_runtime_trial_rejects_image_use_when_disposal_has_started(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    if action != "attach":
        assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    candidate.verification.reset_mock()
    states = candidate.states()
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    (candidate.result.attempt_directory(scope) / "candidate-disposal.json").touch()

    assert launch.main(candidate.command(RECIPES[0], action)) == 1

    assert "candidate image disposal" in capsys.readouterr().err
    assert candidate.states() == states
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("updated_installation", [False, True])
def test_attach_rejects_unrelated_image_before_creating_trial(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    updated_installation: bool,
) -> None:
    unrelated = DockerBuild()
    monkeypatch.setattr(
        jobs,
        "_inspect_result",
        lambda image, job, _: ORIGINAL_INSPECT_RESULT(image, job, unrelated.capture),
    )

    options = {}
    if updated_installation:
        stamp = candidate.prefix / "app/VERSION"
        changed = stamp.read_bytes() + b"\n"
        stamp.write_bytes(changed)
        options["verification-stamp"] = hashlib.sha256(changed).hexdigest()

    assert launch.main(candidate.command(RECIPES[0], "attach", **options)) == 1

    assert "does not belong to the approved attempt" in capsys.readouterr().err
    assert not candidate.states()
    candidate.verification.assert_not_called()


def test_adopt_and_rollback_preserve_canonical_recipe_when_shared_build_results_diverge(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = candidate.prefix / "app"
    original = discover_recipes(app / "recipes")
    manifest = original[RECIPES[0]].directory / "config/launch.json"
    original_manifest = manifest.read_bytes()
    predecessor_image = original[RECIPES[0]].image
    image_tags = {predecessor_image: BASE_IMAGE}
    queried_images = []
    mounts: list[dict[str, object]] = []
    output = upgrade_strata.output

    def docker(*args: str) -> str:
        if args[:2] == ("container", "ls"):
            assert all("ancestor=" not in arg for arg in args)
            return IDENTITY if mounts else ""
        if args == ("container", "inspect", IDENTITY):
            return json.dumps(
                [
                    {
                        "Id": IDENTITY,
                        "State": {"Status": "exited"},
                        "Config": {
                            "Labels": {
                                "io.llm-recipes.managed": "true",
                                "io.llm-recipes.recipe": RECIPES[1],
                            }
                        },
                        "Mounts": mounts,
                    }
                ]
            )
        assert args[:2] == ("image", "inspect")
        queried_images.append(args[-1])
        return image_tags.get(args[-1], args[-1])

    def query(*command: str, cwd: Path | None = None) -> str:
        if command[:4] == ("sudo", "docker", "image", "inspect"):
            assert command[-1] == predecessor_image
            return image_tags[predecessor_image]
        return output(*command, cwd=cwd)

    monkeypatch.setattr(upgrade_strata, "output", query)
    monkeypatch.setattr(DockerEngine, "current", lambda **_: FakeMountObserver(docker))
    can_serve = Mock()
    monkeypatch.setattr(upgrade_strata, "check_ready_recipe", can_serve)
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    assert launch.main(candidate.command(RECIPES[1], "attach")) == 1
    capsys.readouterr()

    assert launch.main(candidate.command(RECIPES[0], "adopt")) == 0
    assert launch.main(candidate.command(RECIPES[1], "adopt")) == 1
    assert "model smoke" in capsys.readouterr().err

    listing = subprocess.check_output([candidate.prefix / "bin/llm-recipes", "list", "--json"])
    selected_images = {row["name"]: row["image"] for row in json.loads(listing)}
    assert selected_images[RECIPES[0]] == IMAGE_ID
    assert selected_images[RECIPES[1]] == original[RECIPES[1]].image
    adopted = discover_recipes(app / "recipes", prefix=candidate.prefix)
    assert adopted[RECIPES[0]].image == IMAGE_ID
    assert adopted[RECIPES[0]].directory == original[RECIPES[0]].directory
    assert adopted[RECIPES[1]] == original[RECIPES[1]]
    assert manifest.read_bytes() == original_manifest
    assert "git push" not in capsys.readouterr().out
    monkeypatch.setattr(
        jobs,
        "_inspect_result",
        Mock(side_effect=AssertionError("must not look up candidate during rollback")),
    )
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    (candidate.result.attempt_directory(scope) / "candidate-disposal.json").touch()
    image_tags[predecessor_image] = "sha256:" + "c" * 64
    first, second = (Path(str(candidate.states()[name]["candidate"])) for name in RECIPES)
    release = Path(adopted[RECIPES[0]].runtime).name
    prepared = candidate.models / "recipes" / RECIPES[0] / "prepared" / release
    prepared.mkdir(parents=True)
    target_runtime = adopted[RECIPES[0]].runtime_source
    assert target_runtime.is_relative_to(first)
    other_runtime = second / target_runtime.relative_to(first)
    assert other_runtime.is_dir()
    mounts.extend(
        [
            {**bind(candidate.models, writable=False), "Destination": "/models"},
            {**bind(other_runtime, writable=False), "Destination": "/runtime"},
        ]
    )
    mounts.append({**bind(target_runtime, writable=False), "Destination": "/target"})
    assert launch.main(candidate.command(RECIPES[0], "rollback")) == 1
    assert str(target_runtime) in capsys.readouterr().err
    mounts.pop()
    mounts.append(bind(prepared, writable=False))
    assert launch.main(candidate.command(RECIPES[0], "rollback")) == 1
    assert str(prepared) in capsys.readouterr().err
    mounts.pop()
    mounts[0]["RW"] = True
    assert launch.main(candidate.command(RECIPES[0], "rollback")) == 1
    assert str(candidate.models) in capsys.readouterr().err
    mounts[0]["RW"] = False

    assert launch.main(candidate.command(RECIPES[0], "rollback")) == 0

    assert queried_images == [BASE_IMAGE]
    restored = discover_recipes(app / "recipes", prefix=candidate.prefix)
    assert restored[RECIPES[0]].runtime == original[RECIPES[0]].runtime
    assert restored[RECIPES[0]].image == BASE_IMAGE
    assert restored[RECIPES[0]].directory == original[RECIPES[0]].directory
    assert restored[RECIPES[1]] == original[RECIPES[1]]
    assert candidate.verification.call_count == 2
    assert len(candidate.states()) == 2
    assert manifest.read_bytes() == original_manifest


@pytest.mark.parametrize("candidate", ["checkout-only"], indirect=True)
def test_attach_binds_a_first_clean_install_after_checkout_only_build(
    candidate: InstalledCandidate,
) -> None:
    plan, _ = jobs.read_runtime_build(
        jobs.BuildScope(candidate.source, candidate.prefix), candidate.result.identifier
    )
    assert plan.installation_stamp is None

    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    assert launch.main(candidate.command(RECIPES[0], "resume")) == 0

    assert candidate.verification.call_count == 2


@pytest.mark.parametrize("candidate", ["comfyui"], indirect=True)
def test_attach_retains_exact_generated_comfyui_lock_for_lifecycle_checks(
    candidate: InstalledCandidate,
) -> None:
    assert launch.main(candidate.command("comfyui", "attach", candidate=COMFY_RELEASE)) == 0

    state = candidate.states("comfyui")["comfyui"]
    files = state["files"]
    assert isinstance(files, dict)
    (name,) = [name for name in files if name.endswith("/versions.lock.json")]
    lock = Path(str(state["candidate"])) / name
    plan, _ = jobs.read_runtime_build(
        jobs.BuildScope(candidate.source, candidate.prefix), candidate.result.identifier
    )

    assert lock.read_bytes() == plan.versions
    assert upgrade_strata.trial_file_value(Path(name), files[name]) == plan.versions.decode()
