import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
import removal_execution
import removal_journal
from docker_endpoint import DockerEngine
from local_artifacts import reserve_output
from removal_execution import execute_removal, recover_removal
from removal_journal import removal_journal_state, removal_operations, require_no_removal_operations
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
        "alpha",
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
        "alpha",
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
        "alpha",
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
