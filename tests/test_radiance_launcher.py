"""CPU contracts for the pinned Radiance launcher and image check."""

import json
import shlex
import subprocess
from pathlib import Path
from unittest.mock import Mock

import build_runtime
import doctor
import launch
import launcher
import paths
import pytest
import readiness
import yaml
from docker_endpoint import DockerEngine
from radiance_gpu import RadianceDevice
from serving_engines import serving_creations
from serving_start import ServingContainer


@pytest.fixture
def recipe_root(tmp_path: Path) -> Path:
    application = tmp_path / "app"
    runtime = application / "runtimes/radiance"
    pins = runtime / "releases/v2.9.0"
    (pins / "container").mkdir(parents=True)
    descriptor = {"adapter": "radiance", "engine": "radiance", "image": "llm-recipes-radiance:test"}
    (pins / "runtime.json").write_text(json.dumps(descriptor))
    (pins / "container/versions.lock.json").write_text('{"architecture":"gfx1201"}\n')
    (runtime / "scripts").mkdir()
    (runtime / "scripts/serve.sh").write_text("#!/bin/sh\nexit 0\n")
    config = application / "recipes/radiance-example/config"
    config.mkdir(parents=True)
    manifest = {
        "runtime": "radiance/releases/v2.9.0",
        "port": 8090,
        "context": 266240,
        "draft": "off",
        "vision": "off",
    }
    (config / "launch.json").write_text(json.dumps(manifest))
    lock = {
        "model_id": "qwen4-35b-a3b-radiance-iq4r-v4",
        "repository": "StillDeadcode/qwen4-35b-a3b-iqr-v4",
        "revision": "a" * 40,
        "files": [{"path": "model.rad", "size_bytes": 42, "sha256": "b" * 64}],
    }
    (config / "models.lock.json").write_text(json.dumps(lock))
    (config / "radiance.yaml").write_text(
        "server:\n"
        "  host: 0.0.0.0\n"
        "  port: 8090\n"
        "models:\n"
        "  qwen4-35b-a3b:\n"
        "    model: /models/models/qwen4-35b-a3b-radiance-iq4r-v4/model.rad\n"
        "    tp: 1\n"
        "    max-num-seqs: 1\n"
        "    max-model-len: 266240\n"
        "    max-num-batched-tokens: 2048\n"
        "    kv-cache-dtype: i8\n"
        "    ngram-placement: disk\n"
        "    mm-max-patches: 0\n"
        "    checkpoint-slots: 0\n"
        "    num-speculative-tokens: 0\n"
    )
    return application / "recipes"


def test_start_command_renders_local_text_only_profile_for_selected_gpu(
    recipe_root: Path, tmp_path: Path
) -> None:
    recipe = launcher.discover_recipes(recipe_root, local=False)["radiance-example"]
    options = launcher.LaunchOptions(
        "demo", tmp_path / "data", tmp_path / "data/logs/demo", 32768, "off", "off", 18090
    )
    selected = RadianceDevice(Path("/dev/dri/renderD131"), "GPU-0123456789abcdef", (109, 986))

    command = launcher.start_command(
        recipe, options, groups=[], uid=1001, gid=1002, radiance_gpu=selected
    )

    assert command[command.index("--user") + 1] == "1001:1002"
    assert "127.0.0.1:18090:8090" in command
    assert "--device=/dev/dri/renderD131" in command
    assert "--device=/dev/dri" not in command
    assert "ROCR_VISIBLE_DEVICES=GPU-0123456789abcdef" in command
    assert command[-3:] == [recipe.image, "/bin/sh", "/runtime/scripts/serve.sh"]
    setting = next(arg for arg in command if arg.startswith("LLM_RECIPES_RADIANCE_CONFIG="))
    config = yaml.safe_load(setting.split("=", 1)[1])
    assert config["server"] == {"host": "0.0.0.0", "port": 8090}
    assert config["models"]["qwen4-35b-a3b"] == {
        "model": "/models/models/qwen4-35b-a3b-radiance-iq4r-v4/model.rad",
        "tp": 1,
        "max-num-seqs": 1,
        "max-model-len": 32768,
        "max-num-batched-tokens": 2048,
        "kv-cache-dtype": "i8",
        "ngram-placement": "disk",
        "mm-max-patches": 0,
        "checkpoint-slots": 0,
        "num-speculative-tokens": 0,
    }
    assert not options.models.exists()
    assert [file.name for file in launcher.recipe_config_files(recipe)] == [
        "launch.json",
        "radiance.yaml",
        "models.lock.json",
    ]


def test_start_dry_run_leaves_host_and_gpu_unresolved(
    recipe_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(launch, "ROOT", recipe_root.parent)
    gpu = Mock(side_effect=AssertionError("Dry run must not inspect the GPU"))
    sudo = Mock(side_effect=AssertionError("Dry run must not authenticate"))
    monkeypatch.setattr(launch, "radiance_device", gpu)
    monkeypatch.setattr(launch, "refresh_sudo_ticket", sudo)
    root = tmp_path / "unprepared"

    status = launch.main(["start", "radiance-example", "--dry-run", "--models", str(root)])

    assert status == 0
    command = shlex.split(capsys.readouterr().out.partition("\n")[2])
    assert "--device=/dev/dri/renderD<RADIANCE_RENDER_MINOR>" in command
    assert "ROCR_VISIBLE_DEVICES=GPU-<RADIANCE_GPU_UUID>" in command
    assert not root.exists()


@pytest.mark.parametrize(
    ("context", "draft", "vision", "message"),
    [
        (266240, "on", "off", "draft"),
        (266240, "off", "cpu", "vision"),
        (266496, "off", "off", "context"),
    ],
)
def test_validate_options_rejects_unsupported_radiance_overrides(
    tmp_path: Path, context: int, draft: str, vision: str, message: str
) -> None:
    options = launcher.LaunchOptions(
        "demo", tmp_path, tmp_path / "logs/demo", context, draft, vision, 8090
    )

    with pytest.raises(ValueError, match=message):
        launcher.validate_options(options, "radiance")


def test_select_image_rejects_unqualified_override_for_radiance(recipe_root: Path) -> None:
    recipe = launcher.discover_recipes(recipe_root, local=False)["radiance-example"]

    with pytest.raises(ValueError, match="pinned Radiance image"):
        launcher.select_image(recipe, "radiance:unreviewed")


def test_image_check_uses_immutable_image_and_scoped_gpu_without_model_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = RadianceDevice(Path("/dev/dri/renderD130"), "GPU-123456789abcdef0", (101, 103))
    monkeypatch.setattr(build_runtime, "radiance_device", Mock(return_value=device))
    image = "sha256:" + "a" * 64

    command = build_runtime.radiance_image_check_command(image, uid=1001, gid=1002)

    assert command[-1] == image
    assert "--network=none" in command
    assert "--pull=never" in command
    assert command[command.index("--user") + 1] == "1001:1002"
    assert "--device=/dev/dri/renderD130" in command
    assert "--device=/dev/dri" not in command
    assert "ROCR_VISIBLE_DEVICES=GPU-123456789abcdef0" in command
    assert "--mount" not in command


def test_run_image_check_removes_expired_probe_on_original_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = RadianceDevice(Path("/dev/dri/renderD130"), "GPU-123456789abcdef0", (101, 103))
    monkeypatch.setattr(build_runtime, "radiance_device", Mock(return_value=device))
    endpoint = "unix:///run/test/docker.sock"
    engine = DockerEngine(endpoint, interactive=True)
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    identity = "b" * 64
    create = Mock(return_value=ServingContainer(identity, engine))
    monkeypatch.setattr(build_runtime, "create_labeled_container", create)
    monkeypatch.setattr(DockerEngine, "identity", lambda self: "test-daemon")
    monkeypatch.setattr(build_runtime, "runtime_prefix", lambda: tmp_path)
    run = Mock(
        side_effect=[subprocess.TimeoutExpired("docker", 65), subprocess.CompletedProcess([], 0)]
    )
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(subprocess.TimeoutExpired):
        build_runtime.run_radiance_image_check("sha256:" + "a" * 64)

    assert not serving_creations(tmp_path)
    probe, cleanup = (call.args[0] for call in run.call_args_list)
    assert probe == engine.argv("container", "start", "--attach", identity)
    assert cleanup == engine.argv("container", "rm", "--force", identity)


def test_run_image_check_confirms_absence_when_cli_needs_to_authenticate_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = RadianceDevice(Path("/dev/dri/renderD130"), "GPU-123456789abcdef0", (101, 103))
    monkeypatch.setattr(build_runtime, "radiance_device", lambda: device)
    engine = DockerEngine("unix:///run/test/docker.sock", interactive=True)
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    identity = "b" * 64
    monkeypatch.setattr(
        build_runtime,
        "create_labeled_container",
        Mock(return_value=ServingContainer(identity, engine)),
    )
    monkeypatch.setattr(DockerEngine, "identity", lambda self: "test-daemon")
    monkeypatch.setattr(build_runtime, "runtime_prefix", lambda: tmp_path)

    def docker(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        if "start" in command:
            return subprocess.CompletedProcess(command, 0)
        if "-n" in command:
            return subprocess.CompletedProcess(command, 1, stderr="sudo: a password is required")
        return subprocess.CompletedProcess(command, 1, stderr=f"No such container: {identity}")

    monkeypatch.setattr(subprocess, "run", docker)

    assert build_runtime.run_radiance_image_check("sha256:" + "a" * 64) == 0
    assert not serving_creations(tmp_path)


def test_run_image_check_does_not_start_when_creation_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = RadianceDevice(Path("/dev/dri/renderD130"), "GPU-123456789abcdef0", (101, 103))
    monkeypatch.setattr(build_runtime, "radiance_device", Mock(return_value=device))
    engine = DockerEngine("unix:///run/test/docker.sock", interactive=True)
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    observe = Mock(side_effect=subprocess.TimeoutExpired("docker create", 15))
    monkeypatch.setattr(DockerEngine, "observe", observe)
    monkeypatch.setattr(DockerEngine, "identity", Mock(return_value="test-daemon"))
    monkeypatch.setattr(build_runtime, "runtime_prefix", lambda: tmp_path)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(subprocess.TimeoutExpired):
        build_runtime.run_radiance_image_check("sha256:" + "a" * 64)

    observe.assert_called_once()
    assert observe.call_args.args[:2] == ("container", "create")
    assert len(serving_creations(tmp_path)) == 1
    run.assert_not_called()


@pytest.fixture
def tracked_recipe() -> launcher.Recipe:
    root = Path(__file__).resolve().parents[1]
    recipes = launcher.discover_recipes(root / "recipes", local=False)
    return recipes["radiance-qwen4-35b-a3b-iq4r-v4"]


def test_gpu_architecture_reads_published_radiance_lock(tracked_recipe: launcher.Recipe) -> None:
    assert tracked_recipe.gpu_architecture() == "gfx1201"


def test_inspect_recipe_allows_prepare_for_published_radiance_with_missing_image(
    tracked_recipe: launcher.Recipe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = readiness.HostChecks(
        doctor.Finding("Docker", "PASS", "test"),
        doctor.Finding("Devices", "PASS", "test"),
        "now",
    )
    engine = DockerEngine("unix:///run/test/docker.sock", interactive=False)
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    missing = subprocess.CalledProcessError(1, "inspect", stderr="Error: No such image: pinned")
    monkeypatch.setattr(DockerEngine, "observe", Mock(side_effect=missing))
    device = RadianceDevice(Path("/dev/dri/renderD130"), "GPU-123456789abcdef0", (101, 103))
    monkeypatch.setattr(doctor, "radiance_device", Mock(return_value=device))

    report = readiness.inspect_recipe(tracked_recipe, tmp_path, host=host)

    assert report.state == "needs-preparation"
    findings = {finding.id: finding.status for finding in report.findings}
    assert findings["runtime"] == "ready"
    assert findings["image"] == "needs-preparation"
    assert findings["models"] == "needs-preparation"


@pytest.mark.parametrize(
    "verified", [True, False], ids=["retagged-after-inspect", "unverified-tag"]
)
def test_start_uses_only_verified_immutable_image_on_original_daemon(
    tracked_recipe: launcher.Recipe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verified: bool,
) -> None:
    recipe = tracked_recipe
    engine = DockerEngine("unix:///run/test/docker.sock", interactive=True)
    monkeypatch.setattr(DockerEngine, "identity", Mock(return_value="test-daemon"))
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    pinned = build_runtime.plan_build(recipe.runtime_source, recipe.runtime_directory)
    identity = "sha256:" + "1" * 64
    labels = {
        "io.llm-recipes.build-inputs": pinned.fingerprint,
        "io.llm-recipes.build-target": recipe.image,
    }
    observed = json.dumps({"Id": identity, "Config": {"Labels": labels if verified else None}})
    inspect = Mock(return_value=observed)
    monkeypatch.setattr(DockerEngine, "observe", inspect)
    create = Mock(return_value=ServingContainer("a" * 64, engine))
    monkeypatch.setattr(launcher, "create_serving_container", create)
    capture = Mock(return_value=subprocess.CompletedProcess([], 0, f"true {identity}", ""))
    monkeypatch.setattr(launcher, "_capture_quiet", capture)
    monkeypatch.setattr(launcher, "record_start_facts", Mock())
    options = launcher.LaunchOptions(
        "demo", tmp_path, tmp_path / "logs", 32768, "off", "off", 8090, detached=True
    )
    command = launcher.start_command(recipe, options, groups=[], uid=1001, gid=1002)
    run = Mock(return_value=0)

    if not verified:
        with pytest.raises(ValueError, match="provenance"):
            launcher.start_with_facts(recipe, options, command, run)
        create.assert_not_called()
        run.assert_not_called()
        return

    assert launcher.start_with_facts(recipe, options, command, run) == (0, None)
    create_argv, create_engine = create.call_args.args
    assert create_engine is engine
    assert create.call_args.kwargs == {"expected_daemon": "test-daemon"}
    assert create_argv[-3] == identity
    assert recipe.image not in create_argv
    inspect.assert_called_once()


@pytest.mark.parametrize("identities", [("a", "b"), ("a", "a", "b")])
def test_start_refuses_replaced_docker_daemon_between_image_check_and_create(
    tracked_recipe: launcher.Recipe,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identities: tuple[str, ...],
) -> None:
    recipe = tracked_recipe
    engine = DockerEngine("unix:///run/test/docker.sock", interactive=True)
    monkeypatch.setattr(DockerEngine, "current", Mock(return_value=engine))
    monkeypatch.setattr(DockerEngine, "identity", Mock(side_effect=identities))
    inspect = Mock(return_value="sha256:" + "1" * 64)
    monkeypatch.setattr(build_runtime, "verified_radiance_image", inspect)
    observe = Mock(side_effect=AssertionError("Replaced daemon must not be used"))
    monkeypatch.setattr(DockerEngine, "observe", observe)
    monkeypatch.setattr(paths, "runtime_prefix", lambda: tmp_path)
    options = launcher.LaunchOptions(
        "demo", tmp_path, tmp_path / "logs", 32768, "off", "off", 8090, detached=True
    )
    command = launcher.start_command(recipe, options, groups=[], uid=1001, gid=1002)
    run = Mock()

    with pytest.raises(ValueError, match="Docker daemon changed"):
        launcher.start_with_facts(recipe, options, command, run)

    inspect.assert_called_once()
    observe.assert_not_called()
    run.assert_not_called()
