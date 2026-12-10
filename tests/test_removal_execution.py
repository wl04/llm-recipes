import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
import removal_execution
import removal_journal
from docker_endpoint import DockerEngine
from doctor import check_prepared
from launcher import discover_recipes
from local_artifacts import reserve_output
from removal_entries import pin_removal_entry
from removal_execution import execute_removal, recover_removal
from removal_journal import (
    create_deletion_journal,
    removal_journal_state,
    removal_operations,
    require_no_removal_operations,
)
from removal_safety import plan_removal

_PAYLOAD = b"payload"
_DIGEST = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"


@pytest.fixture(autouse=True)
def private_umask() -> Iterator[None]:
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def no_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", lambda *_a, **_k: ())


def _roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    _checkout(checkout)
    return prefix, checkout, models


def _checkout(root: Path) -> None:
    config = root / "recipes/beta/config"
    config.mkdir(parents=True)
    (config / "launch.json").write_text(json.dumps({"runtime": "comfyui", "port": 8188}))
    (config / "models.lock.json").write_text(
        json.dumps(
            {
                "model_id": "shared-model",
                "repository": "models/example",
                "revision": "a" * 40,
                "filename": "model.safetensors",
                "size_bytes": 7,
                "sha256": _DIGEST,
            }
        )
    )
    runtime = root / "runtimes/comfyui"
    (runtime / "container").mkdir(parents=True)
    (runtime / "scripts").mkdir()
    (runtime / "scripts/serve.py").touch()
    (runtime / "runtime.json").write_text(
        json.dumps({"adapter": "comfyui", "engine": "comfyui", "image": "recipes/test:v1"})
    )
    (runtime / "container/versions.lock.json").write_text('{"architecture": "test"}')


def _donor(models: Path) -> Path:
    donor = models / "recipes/alpha/donor.safetensors"
    donor.parent.mkdir(parents=True)
    donor.write_bytes(_PAYLOAD)
    return donor


def _consumer_link(models: Path, donor: Path) -> Path:
    link = models / "recipes/beta/models/checkpoints/model.safetensors"
    link.parent.mkdir(parents=True)
    link.symlink_to(donor)
    return link


def test_execute_removal_refuses_unconfirmed_scope_and_preserves_every_path(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    _consumer_link(models, _donor(models))
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="requires explicit confirmation"):
        execute_removal(plan, confirm=False)

    assert (models / "recipes/alpha/donor.safetensors").read_bytes() == _PAYLOAD
    require_no_removal_operations(prefix)


def test_execute_removal_requires_destructive_confirmation_for_recipe_user_data(
    tmp_path: Path,
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    user_data = models / "recipes/alpha/input/frame.png"
    user_data.parent.mkdir(parents=True)
    user_data.write_bytes(b"frame")
    plan = plan_removal(prefix, models, "alpha")
    assert plan.inventory.user_data

    with pytest.raises(ValueError, match="user data"):
        execute_removal(plan, confirm=True)

    assert user_data.read_bytes() == b"frame"
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_preserves_verified_source_used_by_another_recipe(
    tmp_path: Path,
) -> None:
    prefix, _, models = _roots(tmp_path)
    checkout = tmp_path / "checkout"
    shutil.copytree(checkout / "recipes/beta", checkout / "recipes/alpha")
    recipes = discover_recipes(checkout / "recipes", local=False)
    source = models / "models/shared-model/model.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)
    user = models / "recipes/alpha/user"
    user.mkdir(parents=True)
    (user / "workflow.json").write_text("{}")
    assert check_prepared(recipes["alpha"], models, verify=True).status == "PASS"
    assert check_prepared(recipes["beta"], models, verify=True).status == "PASS"
    identity = source.stat().st_ino

    plan = plan_removal(prefix, models, "alpha")
    execute_removal(
        plan,
        confirm=True,
        confirm_user_data=True,
        engine=DockerEngine("unix:///test.sock", interactive=False),
    )

    assert not user.exists()
    assert source.read_bytes() == _PAYLOAD
    assert source.stat().st_ino == identity
    assert check_prepared(recipes["beta"], models, verify=True).status == "PASS"


def test_reserve_output_refuses_shared_model_bundle_as_writable_logs(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    source = models / "models/shared-model"

    with pytest.raises(ValueError, match="Output overlaps managed data"):
        reserve_output(prefix, models, "beta", source, "logs")

    assert not source.exists()


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_a_journal_from_another_models_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    monkeypatch.setattr(
        removal_execution, "_final_check", Mock(side_effect=ValueError("verification stopped"))
    )
    with pytest.raises(ValueError, match="requires recovery"):
        execute_removal(
            plan,
            confirm=True,
            engine=Mock(spec=DockerEngine),
        )

    (operation,) = removal_operations(prefix)
    other = tmp_path / "other-models"
    other.mkdir()

    with pytest.raises(ValueError, match="was created for"):
        recover_removal(
            prefix,
            other,
            operation,
            engine=Mock(spec=DockerEngine),
        )

    assert removal_journal_state(prefix, operation) == "active"


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_keeps_the_journal_fence_when_final_verification_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    with monkeypatch.context() as stale_plan:
        stale_plan.setattr(removal_execution, "plan_removal", lambda *_a, **_k: plan)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    assert not (models / "recipes/alpha").exists()
    (operation,) = removal_operations(prefix)
    assert removal_journal_state(prefix, operation) == "active"
    with pytest.raises(ValueError, match="requires reconciliation"):
        require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_finishes_a_partially_applied_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    plan = plan_removal(prefix, models, "alpha")
    checks = removal_execution._check_mounts
    scopes: list[tuple[Path, ...]] = []

    def interrupted(prefix: Path, models: Path, checked: tuple[Path, ...]) -> None:
        scopes.append(checked)
        checks(prefix, models, checked)
        if len(scopes) == 2:
            raise ValueError("injected mount alias at a quarantine name")

    with monkeypatch.context() as interrupted_run:
        interrupted_run.setattr(removal_execution, "_check_mounts", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    (record,) = list((prefix / "ownership/outputs").glob("*.json"))
    assert not logs.exists()
    assert record.is_file()
    assert (models / "recipes/alpha/donor.safetensors").is_file()

    recovered = recover_removal(
        prefix,
        models,
        operation,
        engine=Mock(spec=DockerEngine),
    )

    assert not (models / "recipes/alpha").exists()
    assert not logs.exists()
    assert removal_operations(prefix) == ()
    assert not list((prefix / "operations/removal").iterdir())
    assert operation in recovered.operation


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_finishes_interrupted_journal_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    with monkeypatch.context() as interrupted_retirement:
        interrupted_retirement.setattr(
            removal_journal, "_purge_retired_directory", Mock(side_effect=OSError("interrupted"))
        )
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert removal_journal_state(prefix, operation) == "retiring"

    recover_removal(
        prefix,
        models,
        operation,
        engine=Mock(spec=DockerEngine),
    )

    assert removal_operations(prefix) == ()
    assert not list((prefix / "operations/removal").iterdir())


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_converges_when_the_operation_already_finished(
    tmp_path: Path,
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    result = execute_removal(
        plan,
        confirm=True,
        engine=Mock(spec=DockerEngine),
    )

    again = recover_removal(
        prefix,
        models,
        result.operation,
        engine=Mock(spec=DockerEngine),
    )

    assert again.deleted == ()
    require_no_removal_operations(prefix)


@pytest.mark.parametrize("staging_recipe", ["alpha", "beta"])
def test_execute_removal_keeps_unresolved_legacy_staging(
    tmp_path: Path, staging_recipe: str
) -> None:
    prefix, _, models = _roots(tmp_path)
    _consumer_link(models, _donor(models))
    staging = models / "recipes" / staging_recipe / "models/.lifecycle-transfer-orphan"
    staging.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="blocked"):
        execute_removal(
            plan,
            confirm=True,
            engine=Mock(spec=DockerEngine),
        )

    assert staging.is_dir()
    assert (models / "recipes/alpha/donor.safetensors").is_file()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_removes_ownership_records_of_nested_outputs(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    outer = models / "baselines/alpha"
    stamp = outer / "20260212T090000Z"
    stamp.mkdir(parents=True)
    reserve_output(prefix, models, "alpha", stamp, "baselines")
    (stamp / "server-logs").mkdir()
    plan = plan_removal(prefix, models, "alpha")

    execute_removal(
        plan,
        confirm=True,
        engine=Mock(spec=DockerEngine),
    )

    assert not outer.exists()
    assert not list((prefix / "ownership/outputs").glob("*.json"))
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)
    assert plan_removal(prefix, models, "alpha").inventory.artifacts == ()


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_a_journal_covering_another_recipes_record(
    tmp_path: Path,
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    foreign = models / "logs/gamma"
    foreign.mkdir(parents=True)
    reserve_output(prefix, models, "gamma", foreign, "logs")
    plan = plan_removal(prefix, models, "alpha")
    record = next((prefix / "ownership/outputs").glob("*.json"))
    identity = record.stat()
    targets = [
        *removal_execution._targets(plan),
        (record, (identity.st_dev, identity.st_ino)),
    ]
    operation = uuid4().hex
    entries = tuple(
        pin_removal_entry(path, pinned, operation=operation, index=index)
        for index, (path, pinned) in enumerate(targets)
    )
    with create_deletion_journal(prefix, operation, models, "alpha", entries):
        pass

    with pytest.raises(ValueError, match="covers an unplanned path"):
        recover_removal(
            prefix,
            models,
            operation,
            engine=Mock(spec=DockerEngine),
        )

    assert foreign.is_dir()


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_tolerates_its_own_quarantined_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    plan = plan_removal(prefix, models, "alpha")
    directory = prefix / "operations" / "removal"
    sync = os.fsync

    def interrupted(descriptor: int) -> None:
        if Path(os.readlink(f"/proc/self/fd/{descriptor}")).parent == directory and list(
            models.glob("**/.lifecycle-remove-*")
        ):
            raise OSError("interrupted after quarantine")
        sync(descriptor)

    with monkeypatch.context() as stopped:
        stopped.setattr("removal_journal.os.fsync", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    quarantined = list(models.glob("**/.lifecycle-remove-*"))
    assert quarantined
    assert any(
        blocker.startswith("Unresolved log ownership:")
        for blocker in plan_removal(prefix, models, "alpha").inventory.blockers
    )

    recover_removal(
        prefix,
        models,
        operation,
        engine=Mock(spec=DockerEngine),
    )

    assert not quarantined[0].exists()
    assert not logs.exists()
    assert not (models / "recipes/alpha").exists()
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_converges_on_a_nested_outputs_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    _donor(models)
    stamp = models / "baselines/alpha/20260212T090000Z"
    stamp.mkdir(parents=True)
    reserve_output(prefix, models, "alpha", stamp, "baselines")
    plan = plan_removal(prefix, models, "alpha")
    (record,) = list((prefix / "ownership/outputs").glob("*.json"))
    checks = removal_execution._check_mounts

    def interrupted(prefix: Path, models: Path, scopes: tuple[Path, ...]) -> None:
        if record in scopes:
            raise ValueError("injected mount alias at an ownership record")
        checks(prefix, models, scopes)

    with monkeypatch.context() as stopped:
        stopped.setattr(removal_execution, "_check_mounts", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert not stamp.exists()
    assert record.is_file()

    recover_removal(
        prefix,
        models,
        operation,
        engine=Mock(spec=DockerEngine),
    )

    assert not record.exists()
    assert not (models / "baselines/alpha").exists()
    assert not (models / "recipes/alpha").exists()
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_resumes_a_category_scoped_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    donor = _donor(models)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    plan = plan_removal(prefix, models, "alpha", categories=("logs",))
    assert plan.categories == ("logs",)
    checks = removal_execution._check_mounts
    calls = 0

    def interrupted(prefix: Path, models: Path, scopes: tuple[Path, ...]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("injected mount alias at a selected log")
        checks(prefix, models, scopes)

    with monkeypatch.context() as stopped:
        stopped.setattr(removal_execution, "_check_mounts", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert logs.is_dir()

    recover_removal(
        prefix,
        models,
        operation,
        engine=Mock(spec=DockerEngine),
    )

    assert not logs.exists()
    assert donor.is_file()
    assert not list((prefix / "ownership/outputs").glob("*.json"))
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_keeps_exl3_source_and_surviving_recipe_receipt(tmp_path: Path) -> None:
    from doctor import check_prepared
    from exl3_artifacts import inspect_source, record_source_preparation
    from exl3_fixtures import ARTIFACT, PAYLOAD, locked_source, restore_source, write_conversion
    from launcher import discover_recipes

    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "data"))
    runtime = checkout / "runtimes/exllamav3-tabbyapi"
    trials_build = {"engine": "fixture"}
    (runtime / "container").mkdir(parents=True)
    (runtime / "scripts").mkdir()
    (runtime / "scripts/serve.py").touch()
    (runtime / "runtime.json").write_text(
        '{"adapter":"tabbyapi","engine":"exllamav3","image":"fixture:locked"}'
    )
    (runtime / "container/versions.lock.json").write_text(json.dumps(trials_build))
    lock = {
        "target": locked_source("shared-target"),
        "draft": locked_source("draft"),
        "conversion": {"directory": "converted", "arguments": ["-b", "3"]},
    }
    bundle = restore_source(models, "shared-target")
    evidence, _ = inspect_source(bundle, lock["target"], verify=True)
    for name in ("alpha", "beta"):
        config = checkout / "recipes" / name / "config"
        config.mkdir(parents=True)
        (config / "launch.json").write_text(
            '{"runtime":"exllamav3-tabbyapi","port":5000,"context":4096,"draft":"on","vision":"off"}'
        )
        (config / "models.lock.json").write_text(json.dumps(lock))
        prepared = models / "recipes" / name / "prepared/base"
        record_source_preparation(prepared, lock["target"], evidence)
        write_conversion(prepared / "converted", lock, trials_build)
    recipes = discover_recipes(checkout / "recipes", local=False)
    surviving = models / "recipes/beta/prepared/base/converted/prepared.json"
    before = surviving.read_bytes()
    assert all(check_prepared(recipe, models).status == "PASS" for recipe in recipes.values())
    plan = plan_removal(prefix, models, "alpha")

    execute_removal(plan, confirm=True, engine=Mock(spec=DockerEngine))

    assert not (models / "recipes/alpha").exists()
    assert (bundle / ARTIFACT).read_bytes() == PAYLOAD
    assert surviving.read_bytes() == before
    assert check_prepared(recipes["beta"], models).status == "PASS"


def test_reserve_output_rejects_shared_bundle_of_another_known_data_root(tmp_path: Path) -> None:
    prefix, _, primary = _roots(tmp_path)
    secondary = tmp_path / "other-data"
    reserve_output(prefix, secondary, "beta", secondary / "logs/beta", "logs")

    with pytest.raises(ValueError, match="shared model"):
        reserve_output(prefix, primary, "alpha", secondary / "models/source-id", "logs")


@pytest.mark.parametrize("output", ["models", "models/source-id", "models/source-id/logs"])
def test_reserve_output_rejects_reserved_external_model_paths(tmp_path: Path, output: str) -> None:
    prefix, _, primary = _roots(tmp_path)
    external = tmp_path / "other-data" / output

    with pytest.raises(ValueError, match="shared model"):
        reserve_output(prefix, primary, "alpha", external, "logs")

    assert not external.exists()


def test_reserve_output_allows_external_models_name_prefix(tmp_path: Path) -> None:
    prefix, _, primary = _roots(tmp_path)
    output = tmp_path / "models-backup" / "source-id"

    reserve_output(prefix, primary, "alpha", output, "logs")

    assert output.is_dir()


def test_plan_removal_blocks_legacy_output_inside_fresh_restored_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_artifacts

    prefix, _, primary = _roots(tmp_path)
    secondary = tmp_path / "other-data"
    bundle = secondary / "models/source-id"
    with monkeypatch.context() as old_registration:
        old_registration.setattr(
            local_artifacts, "_require_no_shared_source_scope", lambda *_a, **_k: None
        )
        reserve_output(prefix, primary, "alpha", bundle, "logs")
    source = bundle / "restored.safetensors"
    source.write_bytes(_PAYLOAD)

    plan = plan_removal(prefix, primary, "alpha")

    assert any("shared model" in blocker for blocker in plan.blockers)
    assert source.read_bytes() == _PAYLOAD
    assert not (secondary / ".lifecycle.lock").exists()


def test_execute_removal_rechecks_for_fresh_nested_bundle_immediately_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_containers: None
) -> None:
    prefix, _, primary = _roots(tmp_path)
    output = tmp_path / "registered-output"
    reserve_output(prefix, primary, "alpha", output, "logs")
    plan = plan_removal(prefix, primary, "alpha")
    secondary = output / "other-data"
    source = secondary / "models/source-id/source.safetensors"
    check_mounts = removal_execution._check_mounts

    def restore_after_planning(prefix: Path, models: Path, scopes: tuple[Path, ...]) -> None:
        check_mounts(prefix, models, scopes)
        if scopes[0] == output:
            source.parent.mkdir(parents=True)
            source.write_bytes(_PAYLOAD)

    monkeypatch.setattr(removal_execution, "_check_mounts", restore_after_planning)

    with pytest.raises(ValueError, match=r"requires recovery: .*shared model"):
        execute_removal(
            plan,
            confirm=True,
            engine=DockerEngine("unix:///test.sock", interactive=False),
        )

    assert source.read_bytes() == _PAYLOAD
    assert not (secondary / ".lifecycle.lock").exists()
    assert any(
        "shared model" in blocker for blocker in plan_removal(prefix, primary, "alpha").blockers
    )


@pytest.mark.usefixtures("no_containers")
def test_plan_removal_blocks_implicit_baseline_containing_markerless_source(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    source = models / "baselines/alpha/other-data/models/shared-model/source.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)

    plan = plan_removal(prefix, models, "alpha")

    assert any("shared model" in blocker for blocker in plan.blockers)
    with pytest.raises(ValueError, match="shared model"):
        execute_removal(plan, confirm=True)
    assert source.read_bytes() == _PAYLOAD


@pytest.mark.usefixtures("no_containers")
def test_clean_removes_logs_with_markerless_source_in_excluded_baseline(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    source = models / "baselines/alpha/other-data/models/shared-model/source.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    (logs / "output.log").write_text("fixture")

    plan = plan_removal(prefix, models, "alpha", categories=("logs",))
    execute_removal(
        plan,
        confirm=True,
        engine=DockerEngine("unix:///test.sock", interactive=False),
    )

    assert not logs.exists()
    assert source.read_bytes() == _PAYLOAD


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_keeps_markerless_bundle_in_a_quarantined_implicit_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    baseline = models / "baselines/alpha"
    baseline.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha", categories=("baselines",))
    engine = Mock(spec=DockerEngine)
    write_progress = removal_journal._write_progress

    def interrupt_after_detach(descriptor: int, progress: removal_journal.DeletionProgress) -> None:
        write_progress(descriptor, progress)
        if progress.entries[0].state == "detached":
            raise OSError("Interrupted after detach")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(removal_journal, "_write_progress", interrupt_after_detach)
        with pytest.raises(ValueError, match="Interrupted after detach"):
            execute_removal(plan, confirm=True, engine=engine)

    (operation,) = removal_operations(prefix)
    (entry,) = removal_journal.read_deletions(prefix, operation).entries
    source = entry.quarantine / "other-data/models/shared-model/source.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)

    with pytest.raises(ValueError, match=r"requires recovery: .*shared model"):
        recover_removal(prefix, models, operation, engine=engine)

    assert source.read_bytes() == _PAYLOAD
    assert removal_operations(prefix) == (operation,)


def test_plan_removal_blocks_external_output_containing_a_managed_data_root(tmp_path: Path) -> None:
    from lifecycle_locks import data_guard

    prefix, _, primary = _roots(tmp_path)
    output = tmp_path / "registered-output"
    reserve_output(prefix, primary, "alpha", output, "logs")
    secondary = output / "other-data"
    with data_guard(secondary, exclusive=False):
        bundle = secondary / "models/source-id"
        bundle.mkdir(parents=True)
        (bundle / "source.safetensors").write_bytes(_PAYLOAD)

    plan = plan_removal(prefix, primary, "alpha")

    assert any(
        str(bundle.parent) in blocker and "shared model" in blocker for blocker in plan.blockers
    )


@pytest.mark.parametrize(
    "layout", ["recipes/beta", "comfyui-backups/old/beta", "comfyui-trials/v1/beta"]
)
def test_execute_removal_leaves_legacy_link_chain_and_recipe_intact(
    tmp_path: Path, layout: str
) -> None:
    prefix, _, models = _roots(tmp_path)
    source = _donor(models)
    alias = models / "projectors/legacy.safetensors"
    alias.parent.mkdir()
    alias.symlink_to(source)
    survivor = models / layout / "legacy.safetensors"
    survivor.parent.mkdir(parents=True)
    survivor.symlink_to(alias)

    with pytest.raises(ValueError, match="Legacy consumer depends on removal scope"):
        execute_removal(
            plan_removal(prefix, models, "alpha"),
            confirm=True,
        )

    assert survivor.is_symlink()
    assert alias.is_symlink()
    assert survivor.read_bytes() == _PAYLOAD
    assert removal_operations(prefix) == ()


@pytest.mark.parametrize("schema", [3, 317])
@pytest.mark.parametrize("state", ["pending", "completed"])
def test_recover_removal_refuses_unsupported_operations_without_mutating_scope(
    tmp_path: Path, schema: int, state: str
) -> None:
    prefix, _, models = _roots(tmp_path)
    target = _donor(models).parent
    operation = uuid4().hex
    entry = pin_removal_entry(
        target, (target.stat().st_dev, target.stat().st_ino), operation=operation, index=0
    )
    with create_deletion_journal(prefix, operation, models, "alpha", (entry,)) as journal:
        if state == "completed":
            journal.remove_entries()
    record = prefix / "operations/removal" / operation / "deletion.json"
    payload = json.loads(record.read_bytes())
    payload["schema"] = schema
    record.write_text(json.dumps(payload, sort_keys=True) + "\n")

    with pytest.raises(ValueError, match=r"Unsupported deletion journal schema.*compatible"):
        recover_removal(prefix, models, operation)

    assert target.exists() == (state == "pending")
    assert json.loads(record.read_bytes()) == payload
    with pytest.raises(ValueError, match="requires reconciliation"):
        require_no_removal_operations(prefix)


@pytest.mark.parametrize("retired", [False, True])
def test_recover_removal_keeps_legacy_exchange_evidence(tmp_path: Path, retired: bool) -> None:
    prefix, _, models = _roots(tmp_path)
    target = _donor(models).parent
    operation = uuid4().hex
    registry = prefix / "operations/removal"
    marker = registry / (f".retired-{operation}" if retired else operation)
    if retired:
        marker.mkdir(parents=True)
    else:
        identity = target.stat()
        entry = pin_removal_entry(
            target, (identity.st_dev, identity.st_ino), operation=operation, index=0
        )
        with create_deletion_journal(prefix, operation, models, "alpha", (entry,)):
            pass
    evidence = marker / f"transfer-{'a' * 64}.json"
    evidence.write_text('{"published": true}\n')

    with pytest.raises(ValueError, match="Use compatible software"):
        recover_removal(prefix, models, operation)

    assert evidence.read_text() == '{"published": true}\n'
    assert target.is_dir()
    assert removal_operations(prefix) == (operation,)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_user_data_not_authorized_by_saved_intent(tmp_path: Path) -> None:
    prefix, _, models = _roots(tmp_path)
    target = _donor(models).parent
    operation = uuid4().hex
    identity = target.stat()
    entry = pin_removal_entry(
        target, (identity.st_dev, identity.st_ino), operation=operation, index=0
    )
    with create_deletion_journal(prefix, operation, models, "alpha", (entry,)):
        pass
    (target / "input").symlink_to("missing")

    with pytest.raises(ValueError, match="user data explicitly"):
        recover_removal(prefix, models, operation, engine=Mock(spec=DockerEngine))

    assert (target / "input").is_symlink()
    assert removal_operations(prefix) == (operation,)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_replays_when_progress_write_crashes_before_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, models = _roots(tmp_path)
    target = _donor(models).parent
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)
    write_progress = removal_journal._write_progress
    staged_name = f".record-{'f' * 32}"

    def crash_before_replace(descriptor: int, progress: removal_journal.DeletionProgress) -> None:
        if progress.entries[0].state == "detached":
            temporary = os.open(staged_name, os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=descriptor)
            with os.fdopen(temporary, "wb") as stream:
                stream.write(removal_journal._encode(progress))
                stream.flush()
                os.fsync(stream.fileno())
            raise OSError("Interrupted before progress replacement")
        write_progress(descriptor, progress)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(removal_journal, "_write_progress", crash_before_replace)
        with pytest.raises(ValueError, match="Interrupted before progress replacement"):
            execute_removal(plan, confirm=True, engine=engine)

    (operation,) = removal_operations(prefix)
    staged = prefix / "operations/removal" / operation / staged_name
    (entry,) = removal_journal.read_deletions(prefix, operation).entries
    assert entry.state == "pending"
    assert not target.exists()
    assert entry.quarantine.is_dir()
    assert staged.is_file()

    result = recover_removal(prefix, models, operation, engine=engine)

    assert result.deleted == (target,)
    assert not entry.quarantine.exists()
    assert not staged.exists()
    assert removal_operations(prefix) == ()


@pytest.mark.usefixtures("no_containers")
@pytest.mark.parametrize(
    "residue", ["pinned", "durably_detached", "unrecorded", "replaced", "wrong_owner", "wrong_path"]
)
def test_recover_removal_only_replays_its_validated_ownership_record_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, residue: str
) -> None:
    prefix, _, models = _roots(tmp_path)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    (ownership,) = (prefix / "ownership/outputs").iterdir()
    plan = plan_removal(prefix, models, "alpha", categories=("logs",))
    engine = Mock(spec=DockerEngine)
    write_progress = removal_journal._write_progress

    def crash_before_record_detach_is_published(
        descriptor: int, progress: removal_journal.DeletionProgress
    ) -> None:
        if any(entry.path == ownership and entry.state == "detached" for entry in progress.entries):
            if residue == "durably_detached":
                write_progress(descriptor, progress)
            raise OSError("Interrupted before recording ownership detachment")
        write_progress(descriptor, progress)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            removal_journal, "_write_progress", crash_before_record_detach_is_published
        )
        with pytest.raises(ValueError, match="Interrupted before recording ownership detachment"):
            execute_removal(plan, confirm=True, engine=engine)

    (operation,) = removal_operations(prefix)
    (entry,) = [
        e for e in removal_journal.read_deletions(prefix, operation).entries if e.path == ownership
    ]
    assert not ownership.exists()
    assert entry.state == ("detached" if residue == "durably_detached" else "pending")
    quarantine = entry.quarantine
    if residue == "unrecorded":
        quarantine = quarantine.rename(quarantine.with_name(f".lifecycle-remove-{'f' * 32}-0"))
    elif residue == "replaced":
        replacement = quarantine.with_name("replacement")
        replacement.write_bytes(quarantine.read_bytes())
        replacement.replace(quarantine)
    elif residue in {"wrong_owner", "wrong_path"}:
        document = json.loads(quarantine.read_bytes())
        if residue == "wrong_owner":
            document["recipe"] = "beta"
        else:
            document["path"] = str(models / "logs/other")
        quarantine.write_text(json.dumps(document))

    preview = plan_removal(prefix, models, "alpha", categories=("logs",))
    assert any("Invalid output ownership record" in blocker for blocker in preview.blockers)

    if residue not in {"pinned", "durably_detached"}:
        with pytest.raises(ValueError, match="Invalid output ownership record"):
            recover_removal(prefix, models, operation, engine=engine)
        assert quarantine.is_file()
        assert removal_operations(prefix) == (operation,)
        return

    result = recover_removal(prefix, models, operation, engine=engine)

    assert result.deleted == (ownership,)
    assert not quarantine.exists()
    assert not logs.exists()
    assert removal_operations(prefix) == ()
