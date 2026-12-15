import hashlib
import json
from pathlib import Path

import pytest
from exl3_fixtures import ARTIFACT, SOURCE_FILES, locked_source, restore_source
from launcher import Recipe
from readiness import ReadinessFinding, ReadinessReport
from recipe_preparation import _build_labels as read_build_labels
from recipe_preparation import plan_recipe_preparation


@pytest.fixture(autouse=True)
def fake_build_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    import recipe_preparation

    monkeypatch.setattr(recipe_preparation, "_build_labels", lambda _: {})


@pytest.fixture
def recipe(tmp_path: Path) -> Recipe:
    recipe = Recipe(
        "example",
        tmp_path / "recipes/example",
        "exllamav3-tabbyapi",
        tmp_path / "runtimes/exllamav3-tabbyapi",
        "tabbyapi",
        "exllamav3",
        "test/exl3:v1",
        8000,
        8192,
        "off",
        "off",
    )
    for path, content in (
        (
            recipe.directory / "config/models.lock.json",
            json.dumps({"target": locked_source("target"), "draft": locked_source("draft")}),
        ),
        (recipe.runtime_directory / "runtime.json", '{"image": "test/exl3:v1"}'),
        (recipe.runtime_directory / "container/versions.lock.json", "{}"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return recipe


def test_plan_recipe_preparation_uses_effective_options_without_writing_models(
    tmp_path: Path,
    recipe: Recipe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import recipe_preparation

    models = tmp_path / "model data"

    def inspect(selected: Recipe, root: Path) -> ReadinessReport:
        return ReadinessReport(
            selected.name,
            str(root),
            selected.runtime,
            selected.image,
            selected.context,
            selected.draft,
            selected.vision,
            "now",
            "now",
            (
                ReadinessFinding("image", "ready", "sha256:" + "a" * 64),
                ReadinessFinding("models", "needs-preparation", "Missing target"),
            ),
        )

    monkeypatch.setattr(recipe_preparation, "inspect_recipe", inspect)

    plan = plan_recipe_preparation(recipe, models, context=6144, draft="off")

    assert plan.selection.models == str(models)
    assert plan.selection.context == 6144
    assert plan.image_id == "sha256:" + "a" * 64
    assert [stage.name for stage in plan.stages] == ["download"]
    assert not plan.stages[0].gpu
    assert set(plan.stages[0].files) == {f"target/{name}" for name in SOURCE_FILES}
    assert not models.exists()


@pytest.mark.parametrize(
    ("override", "provenance", "expected"),
    [
        (False, "other-tag", "build target differs"),
        (True, "other-tag", "accepted"),
        (True, "wrong-inputs", "provenance differs"),
        (False, "unmanaged", "warning"),
        (True, "unmanaged", "warning"),
        (False, "invalid", "invalid image labels"),
    ],
)
def test_plan_recipe_preparation_checks_managed_provenance_for_ready_images(
    tmp_path: Path,
    recipe: Recipe,
    monkeypatch: pytest.MonkeyPatch,
    override: bool,
    provenance: str,
    expected: str,
) -> None:
    from dataclasses import replace

    import doctor
    import recipe_preparation
    from build_runtime import plan_build
    from test_runtime_build import runtime_inputs

    runtime, pins = runtime_inputs(tmp_path)
    selected = replace(
        recipe, runtime_directory=pins, runtime="example/releases/v1-test", image="example:pinned"
    )
    fingerprint = plan_build(runtime, pins).fingerprint
    identity = "sha256:" + "a" * 64
    if override:
        selected = replace(selected, image=identity, image_override=identity)
    labels: object
    if provenance == "unmanaged":
        labels = None
    elif provenance == "invalid":
        labels = []
    else:
        labels = {
            "io.llm-recipes.build-inputs": "wrong" if provenance == "wrong-inputs" else fingerprint,
            "io.llm-recipes.build-target": "example:candidate",
        }
    monkeypatch.setattr(
        doctor,
        "inspect_command",
        lambda *_: doctor.Finding("Image labels", "PASS", json.dumps(labels)),
    )
    monkeypatch.setattr(recipe_preparation, "_build_labels", read_build_labels)
    monkeypatch.setattr(
        recipe_preparation,
        "inspect_recipe",
        lambda recipe, root: ReadinessReport(
            recipe.name,
            str(root),
            recipe.runtime,
            recipe.image,
            recipe.context,
            recipe.draft,
            recipe.vision,
            "now",
            "now",
            (ReadinessFinding("image", "ready", identity),),
        ),
    )

    plan = plan_recipe_preparation(selected, tmp_path / "models")

    if expected in {"warning", "accepted"}:
        assert not plan.blockers
        assert bool(plan.warnings) == (expected == "warning")
    else:
        assert any(expected in reason for reason in plan.blockers)
    assert plan.image_id == identity
    assert plan.build is None


def test_plan_recipe_preparation_blocks_build_for_unknown_image_override(
    tmp_path: Path,
    recipe: Recipe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    import recipe_preparation

    selected = replace(recipe, image="other/image:v1")
    monkeypatch.setattr(
        recipe_preparation,
        "inspect_recipe",
        lambda recipe, root: ReadinessReport(
            recipe.name,
            str(root),
            recipe.runtime,
            recipe.image,
            recipe.context,
            recipe.draft,
            recipe.vision,
            "now",
            "now",
            (ReadinessFinding("image", "needs-preparation", "Missing"),),
        ),
    )

    plan = plan_recipe_preparation(selected, tmp_path / "models")

    assert plan.build is None
    assert any("override" in message for message in plan.blockers)


@pytest.mark.parametrize("adapter", ["tabbyapi", "strata"])
def test_prepare_recipe_executes_only_approved_download_and_verifies_files(
    tmp_path: Path,
    recipe: Recipe,
    adapter: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sys
    from dataclasses import replace

    import doctor
    import recipe_preparation
    from preparation_commands import PreparationTarget
    from recipe_preparation import prepare_recipe

    recipe = replace(recipe, adapter=adapter)

    models = tmp_path / "models"
    output = models / "models/target/config.json"
    if adapter == "strata":
        output = models / "models/test-model/new.gguf"
        lock = {
            "model_id": "test-model",
            "files": [
                {
                    "path": "new.gguf",
                    "size_bytes": 7,
                    "sha256": hashlib.sha256(b"fixture").hexdigest(),
                }
            ],
        }
        (recipe.directory / "config/models.lock.json").write_text(json.dumps(lock))
    image = "sha256:" + "a" * 64
    calls: list[str] = []

    def inspect(selected: Recipe, root: Path) -> ReadinessReport:
        return ReadinessReport(
            selected.name,
            str(root),
            selected.runtime,
            selected.image,
            selected.context,
            selected.draft,
            selected.vision,
            "now",
            "now",
            (
                ReadinessFinding("image", "ready", image),
                ReadinessFinding(
                    "models", "ready" if output.is_file() else "needs-preparation", "target"
                ),
            ),
        )

    def fake_download(
        target: PreparationTarget, action: str = "models", **kwargs: object
    ) -> list[str]:
        assert target.image == image
        assert target.models == models
        assert kwargs["use_draft"] is False
        if adapter == "strata":
            assert kwargs["use_vision"] is False
            assert kwargs["approved_downloads"] == ("models/test-model/new.gguf",)
            assert (target.models / ".cache").is_dir()
        calls.append(action)
        fixture = ""
        if adapter == "tabbyapi":
            approved = kwargs["approved_files"]
            assert isinstance(approved, tuple)
            assert set(approved) == {f"target/{name}" for name in SOURCE_FILES}
            lock_content = (recipe.directory / "config/models.lock.json").read_bytes()
            assert kwargs["model_lock_sha256"] == hashlib.sha256(lock_content).hexdigest()
            fixture = (
                "sys.path.insert(0, sys.argv[5]); "
                "from exl3_artifacts import inspect_source, record_source_preparation; "
                "spec = json.loads(sys.argv[2]); "
                "files = json.loads(sys.argv[3]); "
                "[(path.parent / name).write_text(content) for name, content in files.items()]; "
                "records, _ = inspect_source(path.parent, spec, verify=True); "
                "record_source_preparation(Path(sys.argv[4]), spec, records)"
            )
        return [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys, json; path = Path(sys.argv[1]); "
            "path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'fixture'); "
            + fixture,
            str(output),
            json.dumps(locked_source("target")),
            json.dumps({name: blob.decode() for name, blob in SOURCE_FILES.items()}),
            str(models / recipe.data_subpath / "prepared/base"),
            str(recipe_preparation.SCRIPTS),
        ]

    monkeypatch.setattr(recipe_preparation, "inspect_recipe", inspect)
    monkeypatch.setattr(recipe_preparation, "_docker_image_id", lambda _: image)
    monkeypatch.setattr(recipe_preparation, "confirm_container_stopped", lambda recipe, name: None)
    monkeypatch.setattr(recipe_preparation, "exl3_command", fake_download)
    monkeypatch.setattr(recipe_preparation, "strata_command", fake_download)
    if adapter == "strata":
        monkeypatch.setattr(
            doctor,
            "check_prepared",
            lambda recipe, models: doctor.Finding(
                "Prepared models",
                "PASS" if output.is_file() else "FAIL",
                "target",
            ),
        )
    plan = plan_recipe_preparation(recipe, models)

    job, state = prepare_recipe(plan, prefix=tmp_path / "prefix")

    assert calls == ["download" if adapter == "tabbyapi" else "models"]
    assert output.is_file()
    assert job is not None
    assert job.state == "completed"
    assert state == "ready"


def test_prepare_cli_dry_run_renders_plan_without_executing(
    tmp_path: Path,
    recipe: Recipe,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    import launch
    import preparation_cli
    import recipe_preparation

    monkeypatch.setattr(launch, "discover_recipes", lambda _, **_kwargs: {recipe.name: recipe})
    monkeypatch.setattr(
        recipe_preparation,
        "inspect_recipe",
        lambda recipe, root: ReadinessReport(
            recipe.name,
            str(root),
            recipe.runtime,
            recipe.image,
            recipe.context,
            recipe.draft,
            recipe.vision,
            "now",
            "now",
            (
                ReadinessFinding("image", "ready", "sha256:" + "a" * 64),
                ReadinessFinding("models", "needs-preparation", "missing"),
            ),
        ),
    )
    monkeypatch.setattr(preparation_cli, "prepare_recipe", lambda *a, **kw: pytest.fail("Executed"))
    models = tmp_path / "models"

    result = launch.main(["prepare", "example", "--models", str(models), "--dry-run", "--json"])

    assert result == 0
    assert json.loads(capsys.readouterr().out)["stages"][0]["name"] == "download"
    assert not models.exists()


def test_prepare_cli_accepts_tracked_comfyui_workflow_without_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    import launch
    import recipe_preparation

    monkeypatch.setattr(
        recipe_preparation, "inspect_recipe", lambda *_: pytest.fail("Docker probed")
    )
    models = tmp_path / "models"

    result = launch.main(
        [
            "prepare",
            "comfyui",
            "--workflow",
            "trellis2",
            "--dry-run",
            "--json",
            "--models",
            str(models),
        ]
    )

    assert result == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["selection"]["assets"] == ["workflow:trellis2"]
    assert plan["stages"][0]["name"] == "assets"
    assert (
        "models/comfy-org-trellis2-int8-convrot/diffusion_models/trellis_2_int8_convrot.safetensors"
        in (plan["stages"][0]["files"])
    )
    assert not models.exists()


def test_prepare_recipe_requires_new_approval_when_equal_size_missing_assets_change(
    tmp_path: Path,
) -> None:
    import json

    from recipe_preparation import prepare_recipe

    recipe = Recipe(
        "custom-comfyui",
        tmp_path / "recipes/custom-comfyui",
        "comfyui",
        tmp_path / "runtimes/comfyui",
        "comfyui",
        "comfyui",
        "test/image:v1",
        8188,
        0,
        "off",
        "off",
    )
    lock = recipe.directory / "config/workflows/example.lock.json"
    lock.parent.mkdir(parents=True)
    pin = {
        "model_id": "pinned-source",
        "repository": "test/repo",
        "revision": "a" * 40,
        "size_bytes": 5,
        "sha256": hashlib.sha256(b"asset").hexdigest(),
    }
    lock.write_text(
        json.dumps(
            [{**pin, "filename": name} for name in ("first.safetensors", "second.safetensors")]
        )
    )
    for control in ("runtime.json", "container/versions.lock.json"):
        path = recipe.runtime_directory / control
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    data_root = tmp_path / "data"
    first = data_root / "models/pinned-source/first.safetensors"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"asset")
    second = first.with_name("second.safetensors")
    approved = plan_recipe_preparation(recipe, data_root, asset="workflow:example")
    first.rename(second)

    with pytest.raises(ValueError, match="plan changed"):
        prepare_recipe(approved, prefix=tmp_path / "prefix")

    assert not first.exists()
    assert second.read_bytes() == b"asset"


def test_plan_recipe_preparation_verifies_restored_bundle_without_network(
    tmp_path: Path, recipe: Recipe, monkeypatch: pytest.MonkeyPatch
) -> None:
    import recipe_preparation

    monkeypatch.setattr(
        recipe_preparation,
        "inspect_recipe",
        lambda selected, root: ReadinessReport(
            selected.name,
            str(root),
            selected.runtime,
            selected.image,
            selected.context,
            selected.draft,
            selected.vision,
            "now",
            "now",
            (ReadinessFinding("models", "needs-preparation", "Unverified"),),
        ),
    )
    restore_source(tmp_path, "target")

    plan = plan_recipe_preparation(recipe, tmp_path)

    assert not plan.blockers
    [stage] = plan.stages
    assert stage.name == "download"
    assert not stage.network
    assert not stage.files
    assert not (tmp_path / recipe.data_subpath / "prepared").exists()


def test_verify_downloads_rejects_changed_source_after_preparation(
    tmp_path: Path, recipe: Recipe
) -> None:
    from exl3_artifacts import inspect_source, record_source_preparation
    from recipe_preparation import _verify_downloads

    spec = locked_source("target")
    folder = restore_source(tmp_path, "target")
    identities, _ = inspect_source(folder, spec, verify=True)
    record_source_preparation(tmp_path / recipe.data_subpath / "prepared/base", spec, identities)
    (folder / ARTIFACT).write_bytes(b"!" * len(SOURCE_FILES[ARTIFACT]))

    with pytest.raises(ValueError, match="Stale EXL3 source verification"):
        _verify_downloads(recipe, tmp_path, source=False)


def test_recover_cli_reports_timeout_as_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import json
    import subprocess

    import launch
    import preparation_cli

    def timeout(*_: object) -> None:
        raise subprocess.TimeoutExpired("docker", 15)

    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path))
    monkeypatch.setattr(preparation_cli, "reconcile_job", timeout)

    assert launch.main(["recover", "1" * 32, "--json"]) == 1
    assert "timed out" in json.loads(capsys.readouterr().out)["error"]


def test_prepare_recipe_passes_approved_model_lock_checksum_after_same_path_change(
    recipe: Recipe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    from unittest.mock import Mock

    import recipe_preparation
    from recipe_preparation import prepare_recipe

    lock_path = recipe.directory / "config/models.lock.json"
    original = lock_path.read_bytes()
    changed_lock = json.loads(original)
    changed_lock["target"]["revision"] = "b" * 40
    models = tmp_path / "data"

    def inspect(selected: Recipe, root: Path) -> ReadinessReport:
        return ReadinessReport(
            selected.name,
            str(root),
            selected.runtime,
            selected.image,
            selected.context,
            selected.draft,
            selected.vision,
            "now",
            "now",
            (
                ReadinessFinding("image", "ready", "sha256:" + "a" * 64),
                ReadinessFinding("models", "needs-preparation", "Missing"),
            ),
        )

    def recheck_image(_tag: str, _image: str) -> None:
        lock_path.write_text(json.dumps(changed_lock))

    command = Mock(side_effect=ValueError("Stop before running Docker"))
    monkeypatch.setattr(recipe_preparation, "inspect_recipe", inspect)
    monkeypatch.setattr(recipe_preparation, "_require_image_id", recheck_image)
    monkeypatch.setattr(recipe_preparation, "exl3_command", command)
    plan = plan_recipe_preparation(recipe, models)

    with pytest.raises(ValueError, match="Stop before running Docker"):
        prepare_recipe(plan, prefix=tmp_path / "prefix")

    assert command.call_args.kwargs["model_lock_sha256"] == hashlib.sha256(original).hexdigest()
