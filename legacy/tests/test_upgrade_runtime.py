import hashlib
import io
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import comfyui_smoke
import comfyui_upgrade
import model_smoke
import pytest
import upgrade_runtime as upgrade
import upgrade_strata as trials
from docker_endpoint import DockerEngine
from exl3_artifacts import inspect_source, record_source_preparation
from exl3_fixtures import ARTIFACT, PAYLOAD, locked_source, restore_source, write_conversion
from launcher import discover_recipes, local_selections
from lifecycle_locks import data_guard, data_root_identity
from paths import runtime_prefix
from test_exllamav3_release import exllamav3_archive
from trial_process import StoppedTrialFailure


def image(tag: str, arch: str = "amd64") -> dict[str, Any]:
    return {
        "name": tag,
        "images": [{"architecture": arch, "os": "linux", "digest": "sha256:" + "1" * 64}],
    }


@pytest.mark.parametrize("overrides", [["--rocm", "10.3.0"], ["--pytorch", "2.16.0"]])
def test_upgrade_refuses_amd_stack_overrides_for_comfyui(
    checkout: Path,
    overrides: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upgrade, "json_url", lambda url: pytest.fail("Unexpected network access"))

    with pytest.raises(SystemExit) as error:
        upgrade.main(["comfyui", "--prepare-only", *overrides])

    assert error.value.code == 1
    assert "keeps its pinned AMD image" in capsys.readouterr().err


def test_resolver_selects_latest_compatible_numeric_versions() -> None:
    tags = [
        image("rocm10.2.0_ubuntu24.04_py3.12_pytorch_release_" + version)
        for version in ("2.9.0", "2.15.0", "2.16.0rc1")
    ]
    tags += [
        image("rocm10.3.0_ubuntu24.04_py3.13_pytorch_release_2.17.0"),
        image("rocm10.3.0_ubuntu24.04_py3.12_pytorch_release_2.17.0", "arm64"),
    ]
    latest = upgrade.select_image(tags, "3.12", None, None)
    assert (latest.rocm, latest.torch, latest.python) == ("10.2.0", "2.15.0", "3.12")
    assert upgrade.select_image(tags, "3.12", "10.2.0", "2.9.0").torch == "2.9.0"
    with pytest.raises(ValueError, match=r"2\.15\.0"):
        upgrade.select_image(tags, "3.12", "10.2.0", "9.0.0")


def test_resolver_selects_full_dev_tag_for_strata() -> None:
    base = upgrade.select_image([image("10.2.0-full"), image("10.3.0-mini")], None, None, None)
    assert (base.repository, base.tag, base.torch) == ("rocm/dev-ubuntu-24.04", "10.2.0-full", None)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    for subdir in ("runtimes", "recipes", "scripts"):
        shutil.copytree(trials.ROOT / subdir, root / subdir)
    smoke_lock = root / "recipes/comfyui/config/models.lock.json"
    pin = json.loads(smoke_lock.read_text())
    pin.update(size_bytes=len(b"checkpoint"), sha256=hashlib.sha256(b"checkpoint").hexdigest())
    smoke_lock.write_text(json.dumps(pin))
    prefix = tmp_path / "prefix"
    shutil.copytree(root, prefix / "app")
    trials.save(
        prefix / "app/VERSION",
        {
            "version": "2",
            "comfyui_data_guard": True,
            "runtime_selection": 1,
            "trial_registry": str(root / ".git"),
        },
    )
    monkeypatch.setattr(trials, "ROOT", root)
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.return_value = "engine"
    engine.resolve_mount_source.side_effect = lambda path: path.resolve(strict=True)
    engine.observe.side_effect = lambda *args: trials.output("sudo", "docker", *args)
    monkeypatch.setattr(DockerEngine, "current", lambda **_: engine)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "weights"))
    subprocess.run(["git", "init", "-qb", "main"], cwd=root, check=True)
    for key, value in (("user.name", "fixture"), ("user.email", "test@example.org")):
        subprocess.run(["git", "config", key, value], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=root, check=True)
    return root


def test_upgrade_stages_comfyui_and_resumes_from_saved_inputs(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    runtime = checkout / "runtimes/comfyui/container"
    lines = (runtime / "requirements.in").read_bytes().splitlines()[3:]
    upstream = b"\n".join([b"torch", b"torchvision", *lines, b""])
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        item = tarfile.TarInfo("ComfyUI-source/requirements.txt")
        item.size = len(upstream)
        tar.addfile(item, io.BytesIO(upstream))
    monkeypatch.setattr(upgrade, "json_url", lambda url: {"tag_name": "v99.1.2"})
    monkeypatch.setattr(trials, "resolve_revision", lambda *args: "b" * 40)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *args, **kw: io.BytesIO(archive.getvalue())
    )
    monkeypatch.setattr(trials, "build_or_check", lambda *args: pytest.fail("Unexpected Docker"))

    assert upgrade.main(["comfyui", "--prepare-only", "--pytorch", "current"]) == 0

    (record_path,) = (checkout / ".git/comfyui-trials").glob("*.json")
    state = json.loads(record_path.read_text())
    key = record_path.stem
    assert key.startswith("v99.1.2-rocm10.2.0-torch2.15.0-")
    candidate = Path(state["candidate"]) / "runtimes/comfyui/releases" / key / "container"
    original_deps = (runtime / "requirements.lock").read_bytes()
    assert (candidate / "requirements.lock").read_bytes() == original_deps
    lock = json.loads((candidate / "versions.lock.json").read_text())
    donor = json.loads((runtime / "versions.lock.json").read_text())
    for field in ("base_image", "python_version", "torch_version", "torchvision_version"):
        assert lock[field] == donor[field]
    assert lock["comfyui_version"] == "99.1.2"
    assert lock["sources"]["ComfyUI"]["revision"] == "b" * 40
    archive_digest = hashlib.sha256(archive.getvalue()).hexdigest()
    assert lock["sources"]["ComfyUI"]["archive_sha256"] == archive_digest
    (candidate / "requirements.in").write_text("edited\n")
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--resume", key, "--prepare-only"])
    (candidate / "requirements.in").unlink()
    monkeypatch.setattr(upgrade, "resolve", lambda *args: pytest.fail("Resume contacted upstream"))
    versions = candidate / "versions.lock.json"
    original = versions.read_bytes()
    versions.write_bytes(original + b"\n")
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--resume", key, "--prepare-only"])
    versions.write_bytes(original)
    (candidate / "requirements.lock").unlink()
    assert upgrade.main(["comfyui", "--resume", key, "--prepare-only"]) == 0
    assert json.loads(record_path.read_text()) == state
    assert not (checkout.parent / "weights").exists()


@pytest.mark.parametrize("checkpoint_available_on_rollback", [True, False])
def test_upgrade_requires_native_smoke_and_preserves_live_data_on_rollback(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    checkpoint_available_on_rollback: bool,
) -> None:
    shared = checkout / "runtimes/comfyui/container"
    upstream = (shared / "requirements.in").read_text().splitlines()[3:]
    monkeypatch.setattr(trials, "resolve_revision", lambda *a: "b" * 40)
    monkeypatch.setattr(
        comfyui_upgrade, "source_requirements", lambda _: ("c" * 64, "\n".join(upstream))
    )
    assert upgrade.main(["comfyui", "--release", "v99.1.2", "--prepare-only"]) == 0
    (record,) = (checkout / ".git/comfyui-trials").glob("*.json")
    key = record.stem
    models = checkout.parent / "weights"
    live = models / "recipes/comfyui"
    user = live / "user/default/workflows/example.json"
    user.parent.mkdir(parents=True)
    user.write_text("workflow")
    models_lock_path = checkout / "recipes/comfyui/config/models.lock.json"
    pin = json.loads(models_lock_path.read_text())
    model = models / "models" / pin["model_id"] / pin["filename"]
    model.parent.mkdir(parents=True)
    model.write_text("checkpoint")
    image_id = "sha256:" + "a" * 64
    monkeypatch.setattr(trials, "build_or_check", lambda *a: image_id)
    receipt = models / f"comfyui-trials/{key}/comfyui/attempt-test/acceptance.json"
    receipt.parent.mkdir(parents=True)

    def accept(*_args: object, **kwargs: object) -> Path:
        receipt.write_text(
            json.dumps(
                {
                    "image_id": image_id,
                    "inputs_sha256": kwargs.get("inputs_sha256"),
                    "recreation_verified": True,
                }
            )
        )
        return receipt

    smoke = Mock(side_effect=accept)

    monkeypatch.setattr(comfyui_smoke, "run", smoke)
    monkeypatch.setattr(comfyui_smoke, "check_gpu_idle", lambda *a: None, raising=False)
    monkeypatch.setattr(trials, "verify_comfyui_image_lock", lambda *a, **kw: None)

    def ready(_recipe: object, _models: Path) -> None:
        if not model.exists():
            pytest.fail("Rollback should not depend on the optional checkpoint")

    monkeypatch.setattr(trials, "check_ready_recipe", ready)
    output = trials.output

    def docker(*args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("sudo", "docker"):
            if "inspect" in args and "image" in args:
                return image_id
            if "--version" in args:
                return "Python 3.12"
            return ""
        return output(*args, cwd=cwd)

    monkeypatch.setattr(trials, "output", docker)
    assert upgrade.main(["comfyui", "--resume", key, "--image-only"]) == 0
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--adopt", key])
    smoke.assert_not_called()
    assert upgrade.main(["comfyui", "--resume", key]) == 0
    smoke.assert_called_once()
    state = json.loads(record.read_text())
    graph = Path(state["candidate"]) / "runtimes/comfyui/workflows/smoke.json"
    initial_graph = graph.read_bytes()
    graph.write_bytes(initial_graph + b"\n")
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--adopt", key])
    graph.write_bytes(initial_graph)
    original_receipt = receipt.read_bytes()
    receipt.unlink()
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--adopt", key])
    receipt.write_bytes(original_receipt + b"\n")
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--adopt", key])
    receipt.write_bytes(original_receipt)
    version = checkout.parent / "prefix/app/VERSION"
    original_version = version.read_text()
    version.write_text('{"version": "2"}\n')
    with pytest.raises(SystemExit):
        upgrade.main(["comfyui", "--adopt", key])
    version.write_text(original_version)
    assert upgrade.main(["comfyui", "--adopt", key]) == 0
    assert len(local_selections("comfyui")) == 1
    if not checkpoint_available_on_rollback:
        model = model.rename(model.with_suffix(".offline"))
    assert upgrade.main(["comfyui", "--delete", key]) == 0

    assert local_selections("comfyui") == []
    assert user.read_text() == "workflow"
    assert model.read_text() == "checkpoint"
    (backup,) = models.glob("**/comfyui-backups/**/example.json")
    assert backup.read_text() == "workflow"


def test_strata_recipes_share_image_pins_and_resume_offline(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = sorted(p.name for p in (checkout / "recipes").glob("*-flash-next-*"))
    assert len(names) >= 2
    monkeypatch.setattr(upgrade, "registry_tags", lambda *args: [image("10.2.0-full")])
    monkeypatch.setattr(upgrade, "json_url", lambda url: {"tag_name": "v0.2.22"})
    monkeypatch.setattr(trials, "release", lambda *args: ("a" * 40, "b" * 64, "0.1.68"))

    for name in names:
        assert upgrade.main([name, "--prepare-only"]) == 0
    records = list((checkout / ".git/strata-trials").glob("*.json"))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    key = records[0].stem
    assert trials.trial_names(record["files"]) == names
    monkeypatch.setattr(upgrade, "resolve", lambda *args: pytest.fail("Resume contacted upstream"))
    assert upgrade.main([names[0], "--resume", key, "--prepare-only"]) == 0
    assert json.loads(records[0].read_text()) == record
    assert not (checkout.parent / "weights").exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_exllama_trial_checks_image_and_only_adopts_on_request(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interrupted: bool,
) -> None:
    recipe = checkout / "recipes" / "tabbyapi-qwen3.8-27b-exl3"
    model_lock_path = recipe / "config/models.lock.json"
    model_lock = json.loads(model_lock_path.read_text())
    target_id = model_lock["target"]["directory"]
    model_lock["target"] = locked_source(target_id)
    model_lock["draft"] = locked_source(model_lock["draft"]["directory"])
    trials.save(model_lock_path, model_lock)
    trials.save(runtime_prefix() / "app" / model_lock_path.relative_to(checkout), model_lock)
    subprocess.run(["git", "add", str(model_lock_path)], cwd=checkout, check=True)
    subprocess.run(["git", "commit", "-qm", "pinned EXL3 fixture"], cwd=checkout, check=True)
    reference = (recipe / "config/launch.json").read_bytes()
    selected = discover_recipes(checkout / "recipes", local=False)[recipe.name]
    source_lock = json.loads(
        (selected.runtime_directory / "container/versions.lock.json").read_text()
    )
    current_torch = source_lock["torch_version"].split("+")[0]
    python_minor = source_lock["python_version"]
    tags = [
        image(f"rocm10.2.0_ubuntu24.04_py{python_minor}_pytorch_release_{v}")
        for v in (current_torch, "99.0.0")
    ]
    monkeypatch.setattr(upgrade, "registry_tags", lambda *args: tags)
    monkeypatch.setattr(trials, "resolve_revision", lambda repo, tag: "b" * 40)
    archive = exllamav3_archive()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(archive))
    build = Mock(return_value="sha256:" + "8" * 64)
    monkeypatch.setattr(trials, "build_or_check", build)
    original = trials.output

    def inspect(*cmd: str, cwd: Path | None = None) -> str:
        if cmd[:2] == ("sudo", "docker"):
            if "inspect" in cmd:
                return "sha256:" + "8" * 64
            if "--version" in cmd:
                return "Python 3.12.3"
            return ""
        return original(*cmd, cwd=cwd)

    monkeypatch.setattr(trials, "output", inspect)
    monkeypatch.setattr(
        upgrade, "prepare_models", lambda *args: pytest.fail("Unexpected model preparation")
    )

    assert (
        upgrade.main(
            [
                recipe.name,
                "--release",
                "v1.6.7",
                "--rocm",
                "10.2.0",
                "--pytorch",
                "current",
                "--image-only",
            ]
        )
        == 0
    )
    file = next((checkout / ".git/exllamav3-tabbyapi-trials").glob("*.json"))
    state = json.loads(file.read_text())
    lock = build.call_args.args[2]
    assert lock["torch_version"] == f"{current_torch}+rocm10.2.0"
    assert lock["sources"]["tabbyAPI"] == source_lock["sources"]["tabbyAPI"]
    assert lock["sources"]["exllamav3"]["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    assert state["container_python"] == "Python 3.12.3"
    assert (recipe / "config/launch.json").read_bytes() == reference
    assert not local_selections(recipe.name)

    monkeypatch.setattr(trials, "check_ready_recipe", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit) as untested:
        upgrade.main([recipe.name, "--adopt", file.stem, "--confirm-model-load"])
    assert untested.value.code == 1
    assert not local_selections(recipe.name)
    assert "model smoke" in capsys.readouterr().err.lower()

    monkeypatch.setattr(upgrade, "prepare_models", Mock())
    smoke = Mock()
    monkeypatch.setattr(model_smoke, "run", smoke)
    candidate = Path(state["candidate"])
    config = candidate / "recipes" / recipe.name / "config"
    data = Path(state["models"])
    weights = data / selected.data_subpath
    target = restore_source(data, target_id)
    prepared = weights / "prepared" / file.stem
    identities, _ = inspect_source(target, model_lock["target"], verify=True)
    record_source_preparation(prepared, model_lock["target"], identities)
    if interrupted:
        predecessor = weights / "prepared" / selected.runtime_directory.name / "predecessor"
        predecessor.parent.mkdir(parents=True)
        predecessor.write_text("retained")
        stage = prepared / f".{model_lock['conversion']['directory']}.partial"
        marker = stage / "preparing.json"
        owner = {"models": model_lock, "image": lock, "operation": "exl3-draft"}
        trials.save(marker, {**owner, "models": {}})
        (stage / "conversion").mkdir()
        with pytest.raises(SystemExit):
            upgrade.main([recipe.name, "--delete", file.stem])
        assert stage.exists()
        assert file.exists()
        trials.save(marker, owner)
        with monkeypatch.context() as mounted:
            mounts = Mock(return_value=[SimpleNamespace(container="fixture", source=stage)])
            mounted.setattr(trials, "inspect_recorded_bindings", mounts)
            with pytest.raises(SystemExit):
                upgrade.main([recipe.name, "--delete", file.stem])
        assert prepared in mounts.call_args.args[0]
        assert stage.exists()

        assert upgrade.main([recipe.name, "--delete", file.stem]) == 0

        assert not prepared.exists()
        assert predecessor.read_text() == "retained"
        assert (target / ARTIFACT).read_bytes() == PAYLOAD
        return
    write_conversion(prepared / model_lock["conversion"]["directory"], model_lock, lock)
    assert upgrade.main([recipe.name, "--resume", file.stem]) == 0
    smoke.assert_called_once()
    assert "--adopt" in capsys.readouterr().out

    native = config / "tabby.yml"
    original_native = native.read_bytes()
    native.write_bytes(original_native + b"\n# changed\n")
    with pytest.raises(SystemExit):
        upgrade.main([recipe.name, "--adopt", file.stem])
    assert not local_selections(recipe.name)

    native.write_bytes(original_native)
    assert upgrade.main([recipe.name, "--adopt", file.stem]) == 0
    assert local_selections(recipe.name) == [state["candidate"]]
    actions = capsys.readouterr().out
    assert "push -u origin" not in actions
    assert "pull --ff-only" not in actions
    assert "Merge the adoption branch into your main checkout" in actions
    assert "worktree remove" in actions
    assert upgrade.main([recipe.name, "--delete", file.stem]) == 0
    assert not local_selections(recipe.name)
    assert not prepared.exists()
    assert (target / ARTIFACT).read_bytes() == PAYLOAD
    assert not file.exists()
    assert upgrade.main([recipe.name, "--delete", file.stem]) == 0


def test_resolver_rejects_python_override_and_strata_pytorch(checkout: Path) -> None:
    name = next((checkout / "recipes").glob("*-flash-next-*")).name
    with pytest.raises(SystemExit):
        upgrade.main([name, "--python", "3.13"])
    with pytest.raises(SystemExit):
        upgrade.main([name, "--pytorch", "2.15.0"])


def test_select_recipes_requires_explicit_recipe_for_restored_only_strata_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).resolve().parents[1]
    catalog = discover_recipes(source / "recipes", local=False)
    target = catalog["strata-qwen3.8-flash-next-unsloth-ud-iq4-xs"]
    data_root = tmp_path / "data"
    shard = data_root / (
        "models/qwen3.8-flash-next-unsloth-ud-iq4-xs/UD-IQ4_XS/"
        "Qwen3.8-Flash-Next-UD-IQ4_XS-00001-of-00004.gguf"
    )
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"fixture")
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))

    with pytest.raises(ValueError, match="No local strata model installations"):
        upgrade.select_recipes("strata", "strata", catalog, data_root)
    selected = upgrade.select_recipes("strata", target.name, catalog, data_root)

    assert selected == [target]
    assert not (data_root / "recipes").exists()


def test_runtime_upgrade_builds_once_and_resumes_saved_installed_recipes(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recipes = discover_recipes(checkout / "recipes", local=False)
    names = sorted(name for name, recipe in recipes.items() if recipe.adapter == "strata")
    for name in names:
        receipt = (
            checkout.parent / "weights" / recipes[name].data_subpath / "prepared/base/prepared.json"
        )
        receipt.parent.mkdir(parents=True)
        receipt.write_text("{}")
    catalog = checkout / "recipes/catalog-only"
    shutil.copytree(recipes[names[0]].directory, catalog)
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(["git", "commit", "-qm", "catalog fixture"], cwd=checkout, check=True)
    monkeypatch.setattr(upgrade, "registry_tags", lambda *args: [image("10.2.0-full")])
    release = Mock(return_value=("a" * 40, "b" * 64, "0.1.68"))
    monkeypatch.setattr(trials, "release", release)
    build = Mock(return_value="sha256:" + "8" * 64)
    monkeypatch.setattr(trials, "build_or_check", build)
    original = trials.output

    def inspect(*cmd: str, cwd: Path | None = None) -> str:
        return "Python 3.12" if "docker" in cmd else original(*cmd, cwd=cwd)

    monkeypatch.setattr(trials, "output", inspect)
    prepared = Mock()
    monkeypatch.setattr(upgrade, "prepare_models", prepared)
    smoke = Mock()
    monkeypatch.setattr(model_smoke, "run", smoke)
    monkeypatch.setattr(model_smoke, "fingerprint", lambda *args: "prepared")

    assert upgrade.main(["strata", "--release", "v0.2.23"]) == 0

    build.assert_called_once()
    assert sorted(release.call_args.args[1]) == names
    assert [call.args[0].name for call in prepared.call_args_list] == names
    record = next((checkout / ".git/strata-trials").glob("*.json"))
    assert [call.args[0].name for call in smoke.call_args_list] == names
    output = capsys.readouterr().out
    options = output.split("\n\n")
    adopt = options.index("Adopt the verified trial")
    discard = options.index("Discard the trial without adopting")
    assert options[adopt + 1].strip().endswith(f"--adopt {record.stem}")
    assert options[discard + 1].strip().endswith(f"--delete {record.stem}")
    for name in names:
        baseline = options.index(f"Optional baseline for {name}")
        assert f"scripts/run_baseline.py run {name}" in options[baseline + 1]
        assert f"--runtime-image {build.return_value}" in options[baseline + 1]
    shutil.rmtree(checkout.parent / "weights")
    prepared.reset_mock()
    assert upgrade.main(["strata", "--resume", record.stem]) == 0
    assert [call.args[0].name for call in prepared.call_args_list] == names
    release.assert_called_once()

    capsys.readouterr()
    smoke.side_effect = [None, ValueError("Model did not generate")]
    with pytest.raises(SystemExit):
        upgrade.main(["strata", "--resume", record.stem])

    captured = capsys.readouterr()
    assert "--adopt" not in captured.out
    assert "--adopt" not in captured.err
    assert f"--resume {record.stem}" in captured.err
    assert f"--delete {record.stem}" in captured.err
    assert "Model did not generate" in captured.err
    assert "model_smoke" not in json.loads(record.read_text())


def test_select_recipes_skips_unprepared_sibling_sharing_verified_source(checkout: Path) -> None:
    recipes = discover_recipes(checkout / "recipes", local=False)
    first = next(recipe for recipe in recipes.values() if recipe.adapter == "tabbyapi")
    sibling = checkout / "recipes/sibling"
    shutil.copytree(first.directory, sibling)
    spec = locked_source("shared-target")
    for recipe in (first.directory, sibling):
        trials.save(recipe / "config/models.lock.json", {"target": spec})
    catalog = discover_recipes(checkout / "recipes", local=False)
    selected = discover_recipes(runtime_prefix() / "app/recipes", local=False)[first.name]
    trials.save(selected.directory / "config/models.lock.json", {"target": spec})
    models = checkout.parent / "weights"
    folder = restore_source(models, "shared-target")
    prepared = models / first.data_subpath / "prepared" / first.runtime_directory.name
    identities, _ = inspect_source(folder, spec, verify=True)
    record_source_preparation(prepared, spec, identities)
    (models / "recipes/sibling/prepared").mkdir(parents=True)

    automatic = upgrade.select_recipes(
        first.runtime_source.name, first.runtime_source.name, catalog, models
    )
    explicit = upgrade.select_recipes(first.runtime_source.name, "sibling", catalog, models)

    assert [recipe.name for recipe in automatic] == [first.name]
    assert [recipe.name for recipe in explicit] == ["sibling"]


@pytest.mark.parametrize("has_writer_intent", [False, True])
def test_prepare_models_reports_confirmed_candidate_failure_only_when_writer_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_writer_intent: bool
) -> None:
    recipe = discover_recipes(trials.ROOT / "recipes", local=False)[
        "strata-qwen3.8-flash-next-ista-iq3-xxs"
    ]
    if has_writer_intent:
        intents = tmp_path / ".lifecycle-writers"
        intents.mkdir()
        (intents / f"{'a' * 32}-direct.intent").touch()
    failed = Mock(side_effect=subprocess.CalledProcessError(1, ["prepare_models.py"]))
    monkeypatch.setattr(upgrade, "run_trial_process", failed)

    with (
        data_guard(tmp_path, exclusive=True) as descriptor,
        pytest.raises(
            ValueError, match=r"model preparation failed|requires reconciliation"
        ) as error,
    ):
        upgrade.prepare_models(
            recipe,
            tmp_path,
            "base",
            "sha256:" + "a" * 64,
            allow_copy=False,
            verify=True,
            data_descriptor=descriptor,
            data_identity=data_root_identity(tmp_path),
            prefix=tmp_path,
            candidate_batch=True,
        )

    assert isinstance(error.value, StoppedTrialFailure) == (not has_writer_intent)
