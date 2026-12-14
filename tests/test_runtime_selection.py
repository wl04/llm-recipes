"""Installed runtime selection through Readiness, Prepare and Start."""

import json
import shutil
from pathlib import Path

import doctor
import pytest
import readiness
import recipe_preparation
from build_runtime import BUILD_INPUTS_LABEL, plan_build
from launcher import Recipe, discover_recipes, resolve_launch_options, start_command
from runtime_selection_fixtures import selection_record

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=["strata", "tabbyapi"])
def selected_recipe(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Recipe, Path, Path]:
    prefix, trial, models = (tmp_path / name for name in ("launcher", "trial", "weights"))
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    canonical = next(
        recipe
        for recipe in discover_recipes(ROOT / "recipes", local=False).values()
        if recipe.adapter == request.param
    )
    app = prefix / "app"
    for root in (app, trial):
        shutil.copytree(canonical.directory, root / "recipes" / canonical.name)
        family = canonical.runtime_source.name
        shutil.copytree(canonical.runtime_source, root / "runtimes" / family)
    candidate = "v99.0.0"
    runtime = trial / "runtimes" / family / "releases" / candidate
    shutil.copytree(canonical.runtime_directory, runtime)
    manifest = trial / "recipes" / canonical.name / "config/launch.json"
    launch = json.loads(manifest.read_text())
    launch["runtime"] = f"{family}/releases/{candidate}"
    manifest.write_text(json.dumps(launch))
    receipt = prefix / "selections" / f"{canonical.name}.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(selection_record(prefix, canonical.name, models, trial).record()))
    manifest.unlink()  # An installed plan has no dependency on the trial recipe.
    recipe = discover_recipes(app / "recipes")[canonical.name]
    return recipe, models, receipt


def _mock_readiness(monkeypatch: pytest.MonkeyPatch, recipe: Recipe) -> None:
    available = doctor.Finding("Host", "PASS", "available")
    monkeypatch.setattr(
        readiness, "inspect_host", lambda: readiness.HostChecks(available, available, "now")
    )
    monkeypatch.setattr(
        doctor, "check_prepared", lambda *_: doctor.Finding("Models", "FAIL", "missing")
    )

    def observe(_label: str, arguments: list[str], _hint: str) -> doctor.Finding:
        assert arguments == ["image", "inspect", recipe.image, "--format", "{{.Id}}"]
        return doctor.Finding("Image", "PASS", recipe.image)

    monkeypatch.setattr(doctor, "inspect_command", observe)
    build = plan_build(recipe.runtime_source, recipe.runtime_directory)
    monkeypatch.setattr(
        recipe_preparation, "_build_labels", lambda _: {BUILD_INPUTS_LABEL: build.fingerprint}
    )
    monkeypatch.setattr(recipe_preparation, "_docker_image_id", lambda _: recipe.image)


def test_effective_selection_uses_the_same_immutable_image_and_explicit_release(
    selected_recipe: tuple[Recipe, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models, receipt = selected_recipe
    _mock_readiness(monkeypatch, recipe)
    options = resolve_launch_options(
        recipe, name=recipe.name, models=models, logs=models / "logs", draft="off", vision="off"
    )
    report = readiness.inspect_recipe(recipe, models, draft="off", vision="off")
    plan = recipe_preparation.plan_recipe_preparation(recipe, models, draft="off", vision="off")
    start = start_command(recipe, options, groups=[], uid=1000, gid=1000)

    assert report.runtime == plan.selection.runtime == recipe.runtime
    assert report.image == plan.image_id == recipe.image == "sha256:" + "b" * 64
    assert plan.build is None
    assert not plan.blockers
    assert start[start.index("--runtime-pin") + 1] == recipe.runtime
    assert recipe.image in start
    assert f"type=bind,src={recipe.directory},dst=/recipes/{recipe.name},readonly" in start

    class ObservedPreparation(Exception):
        pass

    def inspect_argv(_job: object, _stage: str, argv: tuple[str, ...], **_: object) -> None:
        assert argv[argv.index("--runtime-pin") + 1] == recipe.runtime
        assert recipe.image in argv
        assert f"type=bind,src={recipe.directory},dst=/recipes/{recipe.name},readonly" in argv
        raise ObservedPreparation

    monkeypatch.setattr(recipe_preparation, "run_stage", inspect_argv)
    with pytest.raises(ObservedPreparation):
        recipe_preparation.prepare_recipe(plan, prefix=receipt.parents[1])


def test_prepare_recipe_refuses_approval_after_selection_changes(
    selected_recipe: tuple[Recipe, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models, receipt = selected_recipe
    _mock_readiness(monkeypatch, recipe)
    plan = recipe_preparation.plan_recipe_preparation(recipe, models, draft="off", vision="off")
    receipt.write_text("[]")
    monkeypatch.setattr(
        recipe_preparation, "inspect_recipe", lambda *_: pytest.fail("Replanned a stale approval")
    )

    with pytest.raises(ValueError, match="Runtime selection changed; preview"):
        recipe_preparation.prepare_recipe(plan, prefix=receipt.parents[1])

    assert not (receipt.parents[1] / "operations/preparation").exists()


def test_selected_runtime_blocks_an_unverified_root_before_docker(
    selected_recipe: tuple[Recipe, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models, _ = selected_recipe
    wrong = models.with_name("other-root")
    monkeypatch.setattr(readiness, "inspect_host", lambda: pytest.fail("Inspected Docker"))
    options = resolve_launch_options(recipe, name=recipe.name, models=wrong, logs=wrong / "logs")

    report = readiness.inspect_recipe(recipe, wrong)

    assert report.state == "blocked"
    assert "verified only" in report.findings[0].detail
    with pytest.raises(ValueError, match="verified only"):
        recipe_preparation.plan_recipe_preparation(recipe, wrong)
    with pytest.raises(ValueError, match="verified only"):
        start_command(recipe, options, groups=[], uid=1000, gid=1000)
    assert not wrong.exists()


def test_readiness_blocks_when_a_different_image_answers_for_the_pin(
    selected_recipe: tuple[Recipe, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models, _ = selected_recipe
    _mock_readiness(monkeypatch, recipe)
    monkeypatch.setattr(
        doctor, "inspect_command", lambda *_: doctor.Finding("Image", "PASS", "sha256:" + "c" * 64)
    )

    report = readiness.inspect_recipe(recipe, models)

    assert report.state != "ready"
    assert "did not confirm" in next(item.detail for item in report.findings if item.id == "image")


def test_prepare_recipe_keeps_approved_image_override_for_an_installed_unadopted_recipe(
    selected_recipe: tuple[Recipe, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    from launcher import select_image

    adopted, models, receipt = selected_recipe
    receipt.unlink()
    unadopted = discover_recipes(adopted.directory.parent)[adopted.name]
    alternate = "local/alternate:verified"
    identity = "sha256:" + "e" * 64
    selected = select_image(unadopted, alternate)
    _mock_readiness(monkeypatch, selected)

    def observe(_label: str, arguments: list[str], _hint: str) -> doctor.Finding:
        assert arguments[2] == alternate
        return doctor.Finding("Image", "PASS", identity)

    monkeypatch.setattr(doctor, "inspect_command", observe)
    monkeypatch.setattr(recipe_preparation, "_docker_image_id", lambda _: identity)
    preview = recipe_preparation.plan_recipe_preparation(
        selected, models, draft="off", vision="off"
    )
    assert not preview.blockers
    assert preview.stages

    class ObservedStage(Exception):
        pass

    def inspect_argv(_job: object, _stage: str, argv: tuple[str, ...], **_: object) -> None:
        assert identity in argv
        raise ObservedStage

    monkeypatch.setattr(recipe_preparation, "run_stage", inspect_argv)
    with pytest.raises(ObservedStage):
        recipe_preparation.prepare_recipe(preview, prefix=receipt.parents[1])


@pytest.mark.parametrize("command", ["readiness", "prepare", "start"])
def test_cli_targets_only_the_requested_recipe_when_another_selection_has_drifted(
    selected_recipe: tuple[Recipe, Path, Path],
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import launch

    recipe, models, _ = selected_recipe
    healthy = "healthy"
    shutil.copytree(recipe.directory, recipe.directory.with_name(healthy))
    (recipe.runtime_directory / "runtime.json").unlink()
    monkeypatch.setattr(launch, "ROOT", recipe.directory.parents[1])
    observed: list[str] = []

    def invoke(target: Recipe, _settings: object) -> int:
        observed.append(target.name)
        return 0

    monkeypatch.setattr(launch, "_readiness", invoke)
    monkeypatch.setattr(launch, "prepare_command", invoke)
    monkeypatch.setattr(launch, "refresh_sudo_ticket", lambda: None)
    monkeypatch.setattr(launch, "require_ready", lambda *_: None)
    monkeypatch.setattr(launch, "_launch_ready", invoke)

    with pytest.raises(SystemExit):
        launch.main([command, recipe.name, "--models", str(models)])
    assert "runtime.json" in capsys.readouterr().err
    assert not observed

    assert launch.main([command, healthy, "--models", str(models)]) == 0
    assert observed == [healthy]
