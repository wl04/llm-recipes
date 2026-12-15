from pathlib import Path

import pytest
from local_artifacts import inventory_removal, reserve_output

pytestmark = pytest.mark.usefixtures("owner_only_umask")


def test_inventory_removal_distinguishes_owned_paths_and_retained_resources(tmp_path: Path) -> None:
    root = tmp_path / "data"
    prefix = tmp_path / "prefix"
    data = root / "recipes/a"
    shared = root / "projectors"
    baseline = root / "baselines/a"
    external = tmp_path / "external log"
    for directory in (data, shared, baseline):
        directory.mkdir(parents=True)
    reserve_output(prefix, root, "a", external, "logs")
    (external / "server.log").write_text("owned output")

    plan = inventory_removal(prefix, root, "a")

    assert {item.path for item in plan.artifacts} == {data, baseline, external}
    assert not plan.blockers
    assert shared in plan.shared
    assert external.exists()


def test_inventory_removal_blocks_unregistered_legacy_log_even_with_facts(tmp_path: Path) -> None:
    root = tmp_path / "data"
    logs = root / "logs/custom-instance"
    logs.mkdir(parents=True)
    (logs / "facts.json").write_text('{"recipe": "a"}')

    plan = inventory_removal(tmp_path / "prefix", root, "a")

    assert not plan.artifacts
    assert any(str(logs) in reason for reason in plan.blockers)


def test_reserve_output_refuses_shared_source_bundle(tmp_path: Path) -> None:
    data = tmp_path / "data"
    source = data / "models/my-model"

    with pytest.raises(ValueError, match="overlaps managed data"):
        reserve_output(tmp_path / "prefix", data, "a", source, "logs")

    assert not source.exists()


def test_reserve_output_refuses_overlapping_other_recipe_directory(tmp_path: Path) -> None:
    root = tmp_path / "data"
    prefix = tmp_path / "prefix"
    logs = tmp_path / "external"
    reserve_output(prefix, root, "a", logs, "logs")

    with pytest.raises(ValueError, match="ownership"):
        reserve_output(prefix, root, "b", logs / "nested", "logs")

    assert not (logs / "nested").exists()


def test_inventory_removal_detects_changed_registered_directory_identity(tmp_path: Path) -> None:
    root = tmp_path / "data"
    prefix = tmp_path / "prefix"
    logs = root / "logs/owned"
    reserve_output(prefix, root, "a", logs, "logs")
    logs.rename(logs.with_name("moved"))
    logs.mkdir()

    plan = inventory_removal(prefix, root, "a")

    assert not plan.artifacts
    assert any("identity" in reason for reason in plan.blockers)


def test_remove_dry_run_reports_scope_without_mutating_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from launch import main

    root = tmp_path / "data"
    prefix = tmp_path / "prefix"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    data = root / "recipes/example"
    data.mkdir(parents=True)
    (data / "weights").write_bytes(b"unchanged")

    status = main(["remove", "example", "--models", str(root), "--dry-run", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["models"] == str(root)
    assert result["artifacts"][0]["path"] == str(data)
    assert result["artifacts"][0]["kind"] == "models"
    assert (data / "weights").read_bytes() == b"unchanged"
    assert not prefix.exists()


def test_clean_dry_run_preserves_unselected_artifacts_and_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from launch import main

    root, prefix = tmp_path / "data", tmp_path / "prefix"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    model = root / "recipes/a/model.gguf"
    model.parent.mkdir(parents=True)
    (model.parent / "user").mkdir()
    model.write_bytes(b"payload")
    retained = root / "recipes/b/model.gguf"
    retained.parent.mkdir()
    retained.symlink_to(model)
    baseline = root / "baselines/a"
    baseline.mkdir(parents=True)

    status = main(
        ["clean", "a", "--models", str(root), "--artifacts", "baselines", "--dry-run", "--json"]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["categories"] == ["baselines"]
    assert [item["path"] for item in result["artifacts"]] == [str(baseline)]
    assert set(result["artifacts"][0]) == {"path", "kind", "device", "inode", "ownership"}
    assert result["excluded"] == [str(model.parent)]
    assert result["user_data"] == []
    assert "transfers" not in result
    assert baseline.is_dir()
    assert model.read_bytes() == b"payload"
    assert retained.is_symlink()
    assert not prefix.exists()


def test_remove_dry_run_blocks_cross_root_legacy_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from launch import main

    root = tmp_path / "data"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    source = root / "recipes/a/model.gguf"
    retained = root / "recipes/b/model.gguf"
    projector = root / "projectors/model.gguf"
    for path in (source, retained, projector):
        path.parent.mkdir(parents=True)
    source.write_bytes(b"unchanged")
    retained.symlink_to(source)
    projector.symlink_to(retained)

    status = main(["remove", "a", "--models", str(root), "--dry-run", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert status == 1
    assert any(str(projector) in blocker for blocker in result["blockers"])
    assert any(str(retained) in blocker for blocker in result["blockers"])
    assert retained.is_symlink()
    assert projector.is_symlink()


def test_prepare_start_records_external_log_ownership_before_starting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from launcher import discover_recipes, prepare_start, resolve_launch_options

    prefix, data, logs = tmp_path / "prefix", tmp_path / "data", tmp_path / "custom"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    options = resolve_launch_options(recipe, name=recipe.name, models=data, logs=logs)

    prepare_start(recipe, options)

    inventory = inventory_removal(prefix, data, recipe.name)
    assert logs in {item.path for item in inventory.artifacts}
    assert not inventory.blockers


def test_inventory_removal_does_not_claim_nonempty_legacy_logs(tmp_path: Path) -> None:
    prefix, data, logs = tmp_path / "prefix", tmp_path / "data", tmp_path / "custom"
    logs.mkdir()
    (logs / "historic.log").write_text("unknown")
    reserve_output(prefix, data, "a", logs, "logs", allow_legacy=True)

    inventory = inventory_removal(prefix, data, "a")

    assert not inventory.artifacts
    assert inventory.blockers == (f"Unresolved legacy output ownership: {logs}",)


def test_inventory_removal_reports_unverified_default_logs_for_other_recipes(
    tmp_path: Path,
) -> None:
    prefix, data = tmp_path / "prefix", tmp_path / "data"
    logs = data / "logs/custom"
    logs.mkdir(parents=True)
    (logs / "historic.log").write_text("unknown")
    reserve_output(prefix, data, "b", logs, "logs", allow_legacy=True)

    inventory = inventory_removal(prefix, data, "a")

    assert not inventory.artifacts
    assert inventory.blockers == (f"Unresolved log ownership: {logs}",)


def test_reserve_output_allows_default_log_after_shared_parent_use(tmp_path: Path) -> None:
    prefix, data = tmp_path / "prefix", tmp_path / "data"
    logs = data / "logs"
    reserve_output(prefix, data, "a", logs, "logs", allow_legacy=True)
    (logs / "existing.log").write_text("not exclusively owned")

    reserve_output(prefix, data, "b", logs / "instance", "logs", allow_legacy=True)

    assert (logs / "instance").is_dir()
    assert not inventory_removal(prefix, data, "b").artifacts


def test_reserve_output_recreates_missing_log_for_same_owner(tmp_path: Path) -> None:
    prefix, data = tmp_path / "prefix", tmp_path / "data"
    logs = data / "logs/custom"
    reserve_output(prefix, data, "a", logs, "logs")
    logs.rename(logs.with_name("archived"))

    reserve_output(prefix, data, "a", logs, "logs")

    artifacts = inventory_removal(prefix, data, "a").artifacts
    assert len(artifacts) == 1
    assert artifacts[0].path == logs
    assert artifacts[0].inode == logs.stat().st_ino


def test_inventory_removal_rejects_record_without_explicit_verification(tmp_path: Path) -> None:
    import json

    prefix, data = tmp_path / "prefix", tmp_path / "data"
    logs = data / "logs/custom"
    reserve_output(prefix, data, "a", logs, "logs")
    record = next((prefix / "ownership/outputs").iterdir())
    fields = json.loads(record.read_text())
    del fields["verified"]
    record.write_text(json.dumps(fields))

    inventory = inventory_removal(prefix, data, "a")

    assert not inventory.artifacts
    assert inventory.blockers == (f"Invalid output ownership record: {record}",)


def test_reserve_output_allows_unrelated_logs_with_a_historical_trial_output(
    tmp_path: Path,
) -> None:
    from local_artifacts import OutputOwner, _publish_owner, _record_path

    prefix, models = tmp_path / "prefix", tmp_path / "data"
    old_logs = models / "comfyui-trials/v1/alpha/logs"
    old_logs.mkdir(parents=True)
    info = old_logs.stat()
    _publish_owner(
        _record_path(prefix, old_logs),
        OutputOwner(str(models), "alpha", str(old_logs), "logs", info.st_dev, info.st_ino, True),
    )
    safe_logs = models / "logs/beta"

    reserve_output(prefix, models, "beta", safe_logs, "logs")
    with pytest.raises(ValueError, match="managed data"):
        reserve_output(prefix, models, "gamma", old_logs.with_name("new-logs"), "logs")
    plan = inventory_removal(prefix, models, "alpha")

    assert safe_logs.is_dir()
    assert old_logs.is_dir()
    assert any(str(old_logs) in blocker for blocker in plan.blockers)
