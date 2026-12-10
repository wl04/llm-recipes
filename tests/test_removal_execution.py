import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
import removal_execution
import removal_journal
import retained_artifacts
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
from retained_artifacts import Transfer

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
    prefix, checkout, models = _roots(tmp_path)
    _consumer_link(models, _donor(models))
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="requires explicit confirmation"):
        execute_removal(plan, checkout=checkout, trial_registries=(), confirm=False)

    assert (models / "recipes/alpha/donor.safetensors").read_bytes() == _PAYLOAD
    require_no_removal_operations(prefix)


def test_execute_removal_requires_destructive_confirmation_for_recipe_user_data(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    user_data = models / "recipes/alpha/input/frame.png"
    user_data.parent.mkdir(parents=True)
    user_data.write_bytes(b"frame")
    plan = plan_removal(prefix, models, "alpha")
    assert plan.inventory.user_data

    with pytest.raises(ValueError, match="user data"):
        execute_removal(plan, checkout=checkout, trial_registries=(), confirm=True)

    assert user_data.read_bytes() == b"frame"
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_preserves_verified_source_used_by_another_recipe(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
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
        checkout=checkout,
        trial_registries=(),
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
def test_recover_removal_discards_evidence_whose_consumer_scope_no_longer_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    link = _consumer_link(models, donor)
    plan = plan_removal(prefix, models, "alpha")
    retire = removal_journal.DeletionJournal.retire
    attempts = 0

    def flaky(self: removal_journal.DeletionJournal, *, verify: Callable[[], None]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("retirement stopped")
        retire(self, verify=verify)

    monkeypatch.setattr(removal_journal.DeletionJournal, "retire", flaky)

    with pytest.raises(ValueError, match="requires recovery"):
        execute_removal(
            plan,
            checkout=checkout,
            trial_registries=(),
            confirm=True,
            allow_copy=True,
            engine=Mock(spec=DockerEngine),
        )

    (operation,) = removal_operations(prefix)
    token = hashlib.sha256(os.fsencode(link)).hexdigest()
    evidence = prefix / "operations/removal" / operation / f"transfer-{token}.json"
    assert evidence.is_file()
    shutil.rmtree(models / "recipes/beta")

    recovered = recover_removal(
        prefix,
        models,
        operation,
        checkout=checkout,
        trial_registries=(),
        engine=Mock(spec=DockerEngine),
    )

    assert recovered.preserved == ()
    assert not evidence.exists()
    assert not list((prefix / "operations/removal").iterdir())


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_evidence_bound_to_another_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    link = _consumer_link(models, donor)
    plan = plan_removal(prefix, models, "alpha")
    retire = removal_journal.DeletionJournal.retire
    attempts = 0

    def flaky(self: removal_journal.DeletionJournal, *, verify: Callable[[], None]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("retirement stopped")
        retire(self, verify=verify)

    monkeypatch.setattr(removal_journal.DeletionJournal, "retire", flaky)
    with pytest.raises(ValueError, match="requires recovery"):
        execute_removal(
            plan,
            checkout=checkout,
            trial_registries=(),
            confirm=True,
            allow_copy=True,
            engine=Mock(spec=DockerEngine),
        )

    (operation,) = removal_operations(prefix)
    token = hashlib.sha256(os.fsencode(link)).hexdigest()
    evidence = prefix / "operations/removal" / operation / f"transfer-{token}.json"
    document = json.loads(evidence.read_bytes())
    document["link"] = str(models / "recipes/gamma/models/other.gguf")
    evidence.write_text(json.dumps(document, sort_keys=True))

    with pytest.raises(ValueError, match="does not match its identity"):
        recover_removal(
            prefix,
            models,
            operation,
            checkout=checkout,
            trial_registries=(),
            engine=Mock(spec=DockerEngine),
        )

    assert evidence.is_file()
    assert removal_journal_state(prefix, operation) == "active"


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_a_journal_from_another_models_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    monkeypatch.setattr(
        removal_execution, "_final_check", Mock(side_effect=ValueError("verification stopped"))
    )
    with pytest.raises(ValueError, match="requires recovery"):
        execute_removal(
            plan,
            checkout=checkout,
            trial_registries=(),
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
            checkout=checkout,
            trial_registries=(),
            engine=Mock(spec=DockerEngine),
        )

    assert removal_journal_state(prefix, operation) == "active"


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_materializes_retained_consumer_before_deleting_donor(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    link = _consumer_link(models, donor)
    donor_inode = donor.stat().st_ino
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    plan = plan_removal(prefix, models, "alpha")

    result = execute_removal(
        plan,
        checkout=checkout,
        trial_registries=(),
        confirm=True,
        allow_copy=True,
        engine=Mock(spec=DockerEngine),
    )

    assert not (models / "recipes/alpha").exists()
    assert not logs.exists()
    assert not link.is_symlink()
    assert link.read_bytes() == _PAYLOAD
    assert link.stat().st_ino != donor_inode
    assert not list((prefix / "ownership/outputs").glob("*.json"))
    assert not list((prefix / "operations/removal").iterdir())
    assert removal_operations(prefix) == ()
    assert result.preserved == (link,)
    assert {models / "recipes/alpha", logs} <= set(result.deleted)
    assert plan_removal(prefix, models, "alpha").inventory.artifacts == ()


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_shares_certified_immutable_payload_instead_of_copying(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    link = _consumer_link(models, donor)
    donor_inode = donor.stat().st_ino
    plan = plan_removal(prefix, models, "alpha")

    execute_removal(
        plan,
        checkout=checkout,
        trial_registries=(),
        confirm=True,
        immutable=lambda _source, _consumer: True,
        engine=Mock(spec=DockerEngine),
    )

    assert link.stat().st_ino == donor_inode
    assert link.read_bytes() == _PAYLOAD
    assert not donor.exists()


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_keeps_the_journal_fence_when_final_verification_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    with monkeypatch.context() as stale_plan:
        stale_plan.setattr(removal_execution, "plan_removal", lambda *_a, **_k: plan)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                checkout=checkout,
                trial_registries=(),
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
    prefix, checkout, models = _roots(tmp_path)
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
                checkout=checkout,
                trial_registries=(),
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
        checkout=checkout,
        trial_registries=(),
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
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    with monkeypatch.context() as interrupted_retirement:
        interrupted_retirement.setattr(
            removal_journal, "_purge_retired_directory", Mock(side_effect=OSError("interrupted"))
        )
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                checkout=checkout,
                trial_registries=(),
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert removal_journal_state(prefix, operation) == "retiring"

    recover_removal(
        prefix,
        models,
        operation,
        checkout=checkout,
        trial_registries=(),
        engine=Mock(spec=DockerEngine),
    )

    assert removal_operations(prefix) == ()
    assert not list((prefix / "operations/removal").iterdir())


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_converges_when_the_operation_already_finished(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    plan = plan_removal(prefix, models, "alpha")
    result = execute_removal(
        plan,
        checkout=checkout,
        trial_registries=(),
        confirm=True,
        engine=Mock(spec=DockerEngine),
    )

    again = recover_removal(
        prefix,
        models,
        result.operation,
        checkout=checkout,
        trial_registries=(),
        engine=Mock(spec=DockerEngine),
    )

    assert again.deleted == ()
    assert again.preserved == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_blocks_while_retention_staging_is_unresolved(tmp_path: Path) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _consumer_link(models, _donor(models))
    staging = models / "recipes/beta/models/.lifecycle-transfer-orphan"
    staging.mkdir()
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="blocked"):
        execute_removal(
            plan,
            checkout=checkout,
            trial_registries=(),
            confirm=True,
            engine=Mock(spec=DockerEngine),
        )

    assert staging.is_dir()
    assert (models / "recipes/alpha/donor.safetensors").is_file()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_execute_removal_removes_ownership_records_of_nested_outputs(tmp_path: Path) -> None:
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    outer = models / "baselines/alpha"
    stamp = outer / "20260212T090000Z"
    stamp.mkdir(parents=True)
    reserve_output(prefix, models, "alpha", stamp, "baselines")
    (stamp / "server-logs").mkdir()
    plan = plan_removal(prefix, models, "alpha")

    execute_removal(
        plan,
        checkout=checkout,
        trial_registries=(),
        confirm=True,
        engine=Mock(spec=DockerEngine),
    )

    assert not outer.exists()
    assert not list((prefix / "ownership/outputs").glob("*.json"))
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)
    assert plan_removal(prefix, models, "alpha").inventory.artifacts == ()


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_keeps_evidence_bound_to_its_consumer_after_the_plan_reorders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    beta = _consumer_link(models, donor)
    shutil.copytree(checkout / "recipes/beta", checkout / "recipes/gamma")
    gamma = models / "recipes/gamma/models/checkpoints/model.safetensors"
    gamma.parent.mkdir(parents=True)
    gamma.symlink_to(donor)
    plan = plan_removal(prefix, models, "alpha")
    assert {transfer.link for transfer in plan.transfers} == {beta, gamma}
    publish = retained_artifacts.materialize

    def interrupted(transfer: Transfer, **kwargs: object) -> None:
        if transfer.link == gamma:
            raise ValueError("injected staging interruption")
        cast("Callable[..., None]", publish)(transfer, **kwargs)

    with monkeypatch.context() as stopped:
        stopped.setattr(removal_execution, "materialize", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                checkout=checkout,
                trial_registries=(),
                confirm=True,
                allow_copy=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert beta.is_file()
    assert gamma.is_symlink()

    recovered = recover_removal(
        prefix,
        models,
        operation,
        checkout=checkout,
        trial_registries=(),
        allow_copy=True,
        engine=Mock(spec=DockerEngine),
    )

    assert recovered.preserved == (gamma,)
    assert gamma.is_file()
    assert gamma.read_bytes() == _PAYLOAD
    assert beta.read_bytes() == _PAYLOAD
    assert not donor.exists()
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_clears_its_own_unrecorded_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
    donor = _donor(models)
    link = _consumer_link(models, donor)
    plan = plan_removal(prefix, models, "alpha")
    left: list[Path] = []

    def interrupted(_transfer: Transfer, **kwargs: object) -> None:
        staging = kwargs["staging"]
        assert isinstance(staging, Path)
        (staging / "payload").mkdir(parents=True)
        (staging / "payload" / "model.safetensors").write_bytes(_PAYLOAD)
        left.append(staging)
        raise OSError("interrupted while staging")

    with monkeypatch.context() as stopped:
        stopped.setattr(removal_execution, "materialize", interrupted)
        with pytest.raises(ValueError, match="requires recovery"):
            execute_removal(
                plan,
                checkout=checkout,
                trial_registries=(),
                confirm=True,
                allow_copy=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    (staging,) = left
    assert staging.is_dir()
    assert staging.name.startswith(f".lifecycle-transfer-{operation}-")

    recover_removal(
        prefix,
        models,
        operation,
        checkout=checkout,
        trial_registries=(),
        allow_copy=True,
        engine=Mock(spec=DockerEngine),
    )

    assert not staging.exists()
    assert link.is_file()
    assert link.read_bytes() == _PAYLOAD
    assert not donor.exists()
    assert removal_operations(prefix) == ()
    require_no_removal_operations(prefix)


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_refuses_a_journal_covering_another_recipes_record(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = _roots(tmp_path)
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
            checkout=checkout,
            trial_registries=(),
            engine=Mock(spec=DockerEngine),
        )

    assert foreign.is_dir()


@pytest.mark.usefixtures("no_containers")
def test_recover_removal_tolerates_its_own_quarantined_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, checkout, models = _roots(tmp_path)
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
                checkout=checkout,
                trial_registries=(),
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
        checkout=checkout,
        trial_registries=(),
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
    prefix, checkout, models = _roots(tmp_path)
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
                checkout=checkout,
                trial_registries=(),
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
        checkout=checkout,
        trial_registries=(),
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
    prefix, checkout, models = _roots(tmp_path)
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
                checkout=checkout,
                trial_registries=(),
                confirm=True,
                engine=Mock(spec=DockerEngine),
            )

    (operation,) = removal_operations(prefix)
    assert logs.is_dir()

    recover_removal(
        prefix,
        models,
        operation,
        checkout=checkout,
        trial_registries=(),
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

    execute_removal(
        plan, checkout=checkout, trial_registries=(), confirm=True, engine=Mock(spec=DockerEngine)
    )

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
    prefix, checkout, primary = _roots(tmp_path)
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
            checkout=checkout,
            trial_registries=(),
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
    prefix, checkout, models = _roots(tmp_path)
    source = models / "baselines/alpha/other-data/models/shared-model/source.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)

    plan = plan_removal(prefix, models, "alpha")

    assert any("shared model" in blocker for blocker in plan.blockers)
    with pytest.raises(ValueError, match="shared model"):
        execute_removal(plan, checkout=checkout, trial_registries=(), confirm=True)
    assert source.read_bytes() == _PAYLOAD


@pytest.mark.usefixtures("no_containers")
def test_clean_removes_logs_with_markerless_source_in_excluded_baseline(tmp_path: Path) -> None:
    prefix, checkout, models = _roots(tmp_path)
    source = models / "baselines/alpha/other-data/models/shared-model/source.safetensors"
    source.parent.mkdir(parents=True)
    source.write_bytes(_PAYLOAD)
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    (logs / "output.log").write_text("fixture")

    plan = plan_removal(prefix, models, "alpha", categories=("logs",))
    execute_removal(
        plan,
        checkout=checkout,
        trial_registries=(),
        confirm=True,
        engine=DockerEngine("unix:///test.sock", interactive=False),
    )

    assert not logs.exists()
    assert source.read_bytes() == _PAYLOAD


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
