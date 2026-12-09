from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from docker_bindings import ContainerBinding
from docker_endpoint import DockerEngine
from lifecycle_locks import baseline_guard, data_guard, file_guard, trial_guard
from local_artifacts import reserve_output
from removal_entries import pin_removal_entry
from removal_journal import RemovalRecovery, create_deletion_journal
from removal_safety import guard_removal_scope, plan_removal, tolerate_in_flight

pytestmark = pytest.mark.usefixtures("owner_only_umask")


def test_guard_removal_scope_refuses_new_recipe_artifacts_after_preview(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    plan = plan_removal(prefix, models, "alpha")
    (models / "recipes/alpha").mkdir(parents=True)
    engine = Mock(spec=DockerEngine)

    with (
        pytest.raises(ValueError, match="Removal scope changed"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a plan that did not include the newly created artifacts")

    engine.identity.assert_not_called()


def test_plan_cleanup_blocks_overlap_with_an_unselected_registered_output(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    baseline = models / "baselines/alpha"
    logs = baseline / "server-logs"
    reserve_output(prefix, models, "alpha", logs, "logs")
    source = logs / "server.log"
    source.write_text("retained\n")
    dependent = models / "recipes/beta/server.log"
    dependent.parent.mkdir(parents=True)
    dependent.symlink_to(source)

    plan = plan_removal(prefix, models, "alpha", categories=("baselines",))

    assert [item.path for item in plan.inventory.artifacts] == [baseline]
    assert [item.path for item in plan.excluded] == [logs]
    assert plan.transfers == ()
    assert any("overlaps retained logs path" in issue for issue in plan.blockers)


def test_guard_removal_scope_retains_the_preview_categories_during_reinspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    baseline, data = models / "baselines/alpha", models / "recipes/alpha"
    baseline.mkdir(parents=True)
    data.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha", categories=("baselines",))
    engine = Mock(spec=DockerEngine)
    inspect_bindings = Mock(return_value=())
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", inspect_bindings)

    with guard_removal_scope(plan, engine=engine):
        inspect_bindings.assert_called_once_with((baseline,), prefix=prefix, current=engine)

    assert data.is_dir()
    assert baseline.is_dir()


@pytest.mark.parametrize("writer", ["trial", "data", "baseline"])
def test_guard_removal_scope_refuses_while_a_writer_holds_the_lock(
    tmp_path: Path, writer: str
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    plan = plan_removal(prefix, models, "alpha")
    guards = {
        "trial": trial_guard(prefix, exclusive=False),
        "data": data_guard(models, exclusive=False),
        "baseline": baseline_guard(prefix, exclusive=False),
    }
    engine = Mock(spec=DockerEngine)

    with (
        guards[writer],
        pytest.raises(ValueError, match="Operation is busy"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a scope while a writer was active")

    engine.identity.assert_not_called()


def test_guard_removal_scope_refuses_a_stopped_container_mounting_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "recipes/alpha"
    target.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)
    inspection = Mock(return_value=(ContainerBinding("a" * 64, "exited", target, "/data", False),))
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", inspection)

    with (
        pytest.raises(ValueError, match="still mounts"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a scope still mounted into a stopped container")

    inspection.assert_called_once_with((target,), prefix=prefix, current=engine)
    assert target.is_dir()


def test_plan_removal_includes_retained_comfyui_trial_references(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    donor = models / "recipes/alpha"
    donor.mkdir(parents=True)
    weights = donor / "model.safetensors"
    weights.write_bytes(b"weights")
    link = (
        models
        / "comfyui-trials/v1/beta/attempt-01/data/recipes/beta"
        / "models/checkpoints/model.safetensors"
    )
    link.parent.mkdir(parents=True)
    link.symlink_to(weights)

    plan = plan_removal(prefix, models, "alpha")

    assert [(transfer.link, transfer.source) for transfer in plan.transfers] == [(link, weights)]
    assert link.readlink() == weights
    assert weights.read_bytes() == b"weights"


def test_plan_removal_rejects_dangling_redirect_of_comfyui_trial_root(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    (models / "recipes/alpha").mkdir(parents=True)
    (models / "comfyui-trials").symlink_to("missing/../comfyui-trials", target_is_directory=True)

    with pytest.raises(ValueError, match="Not a real consumer directory"):
        plan_removal(prefix, models, "alpha")


def test_plan_removal_reports_blocker_for_nondirectory_consumer_path(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    (models / "recipes/alpha").mkdir(parents=True)
    projectors = models / "projectors"
    projectors.write_text("not a directory")

    plan = plan_removal(prefix, models, "alpha")

    assert plan.blockers == (f"Not a real consumer directory: {projectors}",)


def test_guard_removal_scope_checks_retained_consumer_mounts_before_yielding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    donor = models / "recipes/alpha"
    consumer = models / "recipes/beta"
    donor.mkdir(parents=True)
    consumer.mkdir()
    (donor / "model.gguf").write_bytes(b"weights")
    link = consumer / "model.gguf"
    link.symlink_to("../alpha/model.gguf")
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)
    inspection = Mock(return_value=())
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", inspection)

    with guard_removal_scope(plan, engine=engine):
        inspection.assert_called_once_with((donor, consumer), prefix=prefix, current=engine)
        assert link.is_symlink()


def _published_journal(prefix: Path, models: Path, operation: str, target: Path) -> None:
    info = target.lstat()
    target.parent.chmod(0o700)
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=operation, index=0)
    with create_deletion_journal(prefix, operation, models, "alpha", (entry,)):
        pass


def test_guard_removal_scope_allows_only_the_journal_under_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    recipe = models / "recipes/alpha"
    recipe.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", lambda *_a, **_k: ())
    _published_journal(prefix, models, "a" * 32, recipe)

    with (
        pytest.raises(ValueError, match="requires reconciliation"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a scope while a removal journal awaits reconciliation")

    with (
        pytest.raises(ValueError, match="requires reconciliation"),
        guard_removal_scope(
            plan,
            engine=engine,
            recovery=RemovalRecovery("b" * 32, frozenset({recipe}), models, "alpha"),
        ),
    ):
        pytest.fail("Recovery hid an unrelated removal journal")

    with guard_removal_scope(plan, engine=engine, recovery=RemovalRecovery.read(prefix, "a" * 32)):
        assert recipe.is_dir()


def test_tolerate_in_flight_keeps_blockers_the_journal_does_not_cover(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    (models / "recipes/alpha").mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")
    unrelated = Path("/elsewhere/logs")
    covered = models / "logs/alpha"
    operation = "a" * 32
    own_quarantine = models / f"logs/alpha/.lifecycle-remove-{operation}-1"
    own_staging = models / f"recipes/beta/models/.lifecycle-transfer-{operation}-0a1b2c3d"
    foreign = models / f"logs/gamma/.lifecycle-remove-{'f' * 32}-0"
    blocking = replace(
        plan,
        blockers=(
            f"Unresolved log ownership: {covered}",
            f"Unresolved transfer staging: {own_staging}",
            f"Unresolved log ownership: {own_quarantine}",
            f"Unresolved log ownership: {foreign}",
            f"Output retained by another recipe: {unrelated}",
        ),
    )
    recovery = RemovalRecovery(operation, frozenset({covered}), models, "alpha")

    assert tolerate_in_flight(blocking, recovery).blockers == (
        f"Unresolved log ownership: {foreign}",
        f"Output retained by another recipe: {unrelated}",
    )


def test_removal_recovery_covers_the_quarantine_name_of_its_entries(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    logs = models / "logs/alpha"
    logs.mkdir(parents=True)
    _published_journal(prefix, models, "a" * 32, logs)

    recovery = RemovalRecovery.read(prefix, "a" * 32)

    assert recovery.covered == {logs, logs.parent / f".lifecycle-remove-{'a' * 32}-0"}


def test_guard_removal_scope_rejects_runtime_prefix_inside_model_tree(tmp_path: Path) -> None:
    models = tmp_path / "models"
    prefix = models / "recipes/alpha/installed-runtime"
    prefix.mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")

    with (
        pytest.raises(ValueError, match="separate runtime and model roots"),
        guard_removal_scope(plan),
    ):
        pytest.fail("Approved removal of the runtime prefix")

    assert not (prefix / ".install.lock").exists()


def test_guard_removal_scope_checks_record_for_an_owned_external_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    output = tmp_path / "external-logs"
    output.mkdir()
    reserve_output(prefix, models, "alpha", output, "logs")
    plan = plan_removal(prefix, models, "alpha")
    (owner,) = (prefix / "ownership/outputs").glob("*.json")
    engine = Mock(spec=DockerEngine)
    inspection = Mock(return_value=())
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", inspection)

    with guard_removal_scope(plan, engine=engine):
        inspection.assert_called_once_with((output, owner), prefix=prefix, current=engine)


def test_guard_removal_scope_refuses_replaced_owner_record_after_preview(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    output = tmp_path / "external-logs"
    reserve_output(prefix, models, "alpha", output, "logs")
    plan = plan_removal(prefix, models, "alpha")
    (owner,) = (prefix / "ownership/outputs").glob("*.json")
    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(owner.read_bytes())
    replacement.replace(owner)
    engine = Mock(spec=DockerEngine)

    with (
        pytest.raises(ValueError, match="Removal scope changed"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a different ownership record")


def test_guard_removal_scope_refuses_while_output_registration_holds_lock(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)
    ownership_lock = prefix / "locks/output-ownership.lock"

    with (
        file_guard(ownership_lock, exclusive=True),
        pytest.raises(ValueError, match="Operation is busy: output-ownership"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("Accepted a scope with an active ownership writer")


def test_guard_removal_scope_rejects_replaced_lock_after_docker_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    (models / "recipes/alpha").mkdir(parents=True)
    plan = plan_removal(prefix, models, "alpha")
    engine = Mock(spec=DockerEngine)

    def replace_prefix(*_args: object, **_kwargs: object) -> tuple[()]:
        prefix.rename(prefix.with_name("former"))
        prefix.mkdir()
        return ()

    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", replace_prefix)

    with (
        pytest.raises(ValueError, match="Removal lock changed"),
        guard_removal_scope(plan, engine=engine),
    ):
        pytest.fail("The live runtime prefix is no longer guarded")


def test_plan_removal_reports_untrusted_directories_without_changing_permissions(
    tmp_path: Path,
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    logs = models / "logs/alpha"
    reserve_output(prefix, models, "alpha", logs, "logs")
    nested = logs / "subfolder"
    nested.mkdir()
    unsafe = (logs.parent, nested, prefix / "ownership/outputs")
    for directory in unsafe:
        directory.chmod(0o775)

    plan = plan_removal(prefix, models, "alpha")

    assert set(plan.blockers) == {
        f"Removal directory permits uncoordinated writes: {directory}" for directory in unsafe
    }
    assert all(directory.stat().st_mode & 0o777 == 0o775 for directory in unsafe)


def test_plan_space_separates_logical_from_reclaimable_and_staging_bytes(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    owned = models / "recipes/alpha/models/model.safetensors"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"0123456789")
    shared = models / "recipes/alpha/models/draft.safetensors"
    shared.write_bytes(b"01234")
    consumer_folder = models / "recipes/beta/models"
    consumer_folder.mkdir(parents=True)
    consumer_folder.joinpath("draft.safetensors").hardlink_to(shared)
    payload = models / "recipes/alpha/input/frame.png"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"ab")
    consumer = models / "recipes/beta/input/frame.png"
    consumer.parent.mkdir(parents=True)
    consumer.symlink_to(payload)
    consumer_folder.joinpath("model.safetensors").symlink_to(owned)
    owned.with_name("unused.safetensors").write_bytes(b"abc")

    plan = plan_removal(prefix, models, "alpha")

    assert plan.space.logical_bytes == 20
    assert plan.space.reclaimable_bytes == 3
    assert plan.space.staging_bytes == 12
