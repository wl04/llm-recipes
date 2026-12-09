import os
import shutil
from pathlib import Path

import pytest
import retained_artifacts
from model_artifacts import FileClaim, FileRecord
from retained_artifacts import (
    TransferPublication,
    materialize,
    pin_transfer_inventory,
    plan_preservation,
    resume_materialization,
    retire_recorded_exchange,
    verify_transfer_inventory,
)


def test_materialize_keeps_hardlinks_and_replaces_dependent_file_link(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    source = recipes / "a/model.gguf"
    retained = recipes / "b/model.gguf"
    independent = recipes / "b/shared.gguf"
    for directory in (source.parent, retained.parent):
        directory.mkdir(parents=True)
    source.write_bytes(b"payload")
    retained.symlink_to("../a/model.gguf")
    independent.hardlink_to(source)
    plan = plan_preservation(recipes, (source.parent,))
    assert len(plan.transfers) == 1

    materialize(plan.transfers[0], verify=lambda _: None, immutable=lambda _source, _consumer: True)

    assert not retained.is_symlink()
    assert retained.read_bytes() == b"payload"
    assert retained.stat().st_ino == source.stat().st_ino
    assert independent.stat().st_ino == source.stat().st_ino
    assert source.exists()


def test_materialize_copies_nonpayload_files_inside_directory_link(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    source = recipes / "a/pack"
    retained = recipes / "b/pack"
    source.mkdir(parents=True)
    retained.parent.mkdir()
    (source / "model.gguf").write_bytes(b"payload")
    (source / "receipt.json").write_bytes(b"metadata")
    retained.symlink_to("../a/pack", target_is_directory=True)
    plan = plan_preservation(recipes, (source.parent,))
    assert len(plan.transfers) == 1

    materialize(
        plan.transfers[0],
        verify=lambda _: None,
        allow_copy=True,
        immutable=lambda _source, _consumer: True,
    )

    assert not retained.is_symlink()
    assert (retained / "model.gguf").stat().st_ino == (source / "model.gguf").stat().st_ino
    assert (retained / "receipt.json").stat().st_ino != (source / "receipt.json").stat().st_ino
    assert (retained / "receipt.json").read_bytes() == b"metadata"


@pytest.mark.parametrize("claim", ["matching", "mismatch", "unrecorded", "absent"])
def test_verify_transfer_inventory_checks_the_consumers_exact_staged_bytes(
    tmp_path: Path, claim: str
) -> None:
    donor, consumer = tmp_path / "donor", tmp_path / "consumer"
    donor.mkdir()
    consumer.mkdir()
    source = donor / "pack"
    source.mkdir()
    (source / "model.gguf").write_bytes(b"payload")
    link = consumer / "pack"
    link.symlink_to(source)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    expected_digest = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"
    expected: dict[str, FileRecord] = {}
    if claim != "unrecorded":
        expected["pack/model.gguf"] = {
            "size": 7,
            "mtime_ns": 0,
            "sha256": "0" * 64 if claim == "mismatch" else expected_digest,
        }
    if claim == "absent":
        expected["pack/index.gguf"] = expected["pack/model.gguf"]

    def verify(staged: Path) -> None:
        verify_transfer_inventory(transfer, staged, consumer, expected)

    if claim == "matching":
        materialize(transfer, verify=verify, allow_copy=True)
        assert not link.is_symlink()
    else:
        message = {
            "mismatch": "checksum mismatch",
            "unrecorded": "Unrecorded retained file",
            "absent": "Missing recorded retained file",
        }[claim]
        with pytest.raises(ValueError, match=message):
            materialize(transfer, verify=verify, allow_copy=True)
        assert link.readlink() == source
    assert (source / "model.gguf").read_bytes() == (link / "model.gguf").read_bytes() == b"payload"


@pytest.mark.parametrize("problem", [None, "missing", "digest", "size", "extra"])
def test_pin_transfer_inventory_checks_coverage_and_compatible_consumer_pins(
    tmp_path: Path, problem: str | None
) -> None:
    donor, consumer = tmp_path / "donor", tmp_path / "consumer"
    donor.mkdir()
    consumer.mkdir()
    source = donor / "model.gguf"
    source.write_bytes(b"payload")
    link = consumer / "weights.gguf"
    link.symlink_to(source)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    digest = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"
    legacy: dict[str, FileClaim] = {"weights.gguf": {"sha256": digest}}
    modern: dict[str, FileClaim] = {"weights.gguf": {"sha256": digest, "size": 7}}
    if problem == "missing":
        legacy.clear()
        modern.clear()
    elif problem == "digest":
        modern["weights.gguf"] = {"sha256": "0" * 64, "size": 7}
    elif problem == "size":
        legacy["weights.gguf"] = {"sha256": digest, "size": 8}
    elif problem == "extra":
        modern["weights.gguf/shard.gguf"] = {"sha256": digest, "size": 7}

    if problem is None:
        pinned = pin_transfer_inventory(transfer, consumer, (legacy, modern))

        assert pinned == modern
        legacy.clear()
        modern.clear()
        expected: dict[str, FileClaim] = {"weights.gguf": {"sha256": digest, "size": 7}}
        assert pinned == expected
    else:
        message = {
            "missing": "Unrecorded retained file",
            "digest": "Conflicting retained claims",
            "size": "Conflicting retained claims",
            "extra": "Missing recorded retained file",
        }[problem]
        with pytest.raises(ValueError, match=message):
            pin_transfer_inventory(transfer, consumer, (legacy, modern))
    assert link.readlink() == source
    assert source.read_bytes() == b"payload"


@pytest.mark.parametrize("include_second", [True, False])
def test_pin_transfer_inventory_combines_complementary_claims_for_a_directory(
    tmp_path: Path, include_second: bool
) -> None:
    donor = tmp_path / "donor/pack"
    consumer = tmp_path / "consumer"
    donor.mkdir(parents=True)
    consumer.mkdir()
    (donor / "weights.gguf").write_bytes(b"payload")
    (donor / "index.txt").write_bytes(b"index")
    (consumer / "pack").symlink_to(donor, target_is_directory=True)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    weights: dict[str, FileClaim] = {"pack/weights.gguf": {"size": 7, "sha256": "a" * 64}}
    index: dict[str, FileClaim] = {"pack/index.txt": {"size": 5, "sha256": "b" * 64}}

    if include_second:
        assert pin_transfer_inventory(transfer, consumer, (weights, index)) == weights | index
    else:
        with pytest.raises(ValueError, match=r"Unrecorded retained file: .*/pack/index\.txt"):
            pin_transfer_inventory(transfer, consumer, (weights,))


def test_materialize_preserves_link_and_source_when_verification_fails(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    source = recipes / "a/model.gguf"
    retained = recipes / "b/model.gguf"
    source.parent.mkdir(parents=True)
    retained.parent.mkdir()
    source.write_bytes(b"payload")
    retained.symlink_to("../a/model.gguf")
    plan = plan_preservation(recipes, (source.parent,))

    def reject(_staged: Path) -> None:
        raise ValueError("Unexpected checksum")

    with pytest.raises(ValueError, match="checksum"):
        materialize(plan.transfers[0], verify=reject, allow_copy=True)

    assert retained.readlink() == Path("../a/model.gguf")
    assert source.read_bytes() == b"payload"
    assert list(retained.parent.iterdir()) == [retained]


@pytest.mark.parametrize("after_exchange", [True, False])
def test_materialize_retains_evidence_when_recording_publication_fails(
    tmp_path: Path, after_exchange: bool
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    source = donor / "model.gguf"
    source.write_bytes(b"payload")
    kept = tmp_path / "kept"
    kept.mkdir()
    link = kept / "model.gguf"
    link.symlink_to(source)
    staging = kept / ".lifecycle-transfer-evidence"
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    observed: list[TransferPublication] = []

    def record(evidence: TransferPublication) -> None:
        observed.append(evidence)
        if evidence.published == after_exchange:
            raise OSError("journal write interrupted")

    with pytest.raises(OSError, match="journal write interrupted"):
        materialize(
            transfer,
            verify=lambda _: None,
            allow_copy=True,
            staging=staging,
            record_publication=record,
        )

    assert [item.published for item in observed] == ([False, True] if after_exchange else [False])
    assert all(item.staging == staging and item.entries == observed[0].entries for item in observed)
    displaced = staging / "payload"
    assert displaced.is_symlink() == after_exchange
    assert link.is_symlink() != after_exchange
    assert displaced.read_bytes() == link.read_bytes() == source.read_bytes() == b"payload"


@pytest.mark.parametrize("interruption", ["prepared", "exchanged", "retired"])
def test_resume_materialization_finishes_only_the_recorded_exchange(
    tmp_path: Path, interruption: str
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    link = tmp_path / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def interrupt(record: TransferPublication) -> None:
        if record.published and interruption == "exchanged":
            raise OSError("interrupted")
        records.append(record)
        if not record.published and interruption == "prepared":
            raise OSError("interrupted")

    def verify(payload: Path) -> None:
        assert payload.read_bytes() == b"payload"

    if interruption == "retired":
        materialize(transfer, verify=verify, allow_copy=True, record_publication=interrupt)
    else:
        with pytest.raises(OSError, match="interrupted"):
            materialize(transfer, verify=verify, allow_copy=True, record_publication=interrupt)
    evidence = records[-1]

    resume_materialization(transfer, evidence, verify=verify, record_publication=records.append)

    assert records[-1].published
    assert not evidence.staging.exists()
    assert original.read_bytes() == link.read_bytes() == b"payload"
    assert not link.is_symlink()


@pytest.mark.parametrize("during_verification", [False, True])
def test_resume_materialization_preserves_unowned_staging_entries(
    tmp_path: Path, during_verification: bool
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    link = tmp_path / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def interrupt(evidence: TransferPublication) -> None:
        records.append(evidence)
        raise OSError("interrupted")

    with pytest.raises(OSError, match="interrupted"):
        materialize(transfer, verify=lambda _: None, allow_copy=True, record_publication=interrupt)
    (evidence,) = records
    other = evidence.staging / "unowned"
    if not during_verification:
        other.write_bytes(b"unowned")

    def verify(payload: Path) -> None:
        assert payload.read_bytes() == b"payload"
        other.write_bytes(b"unowned")

    with pytest.raises(ValueError, match="Unrecognized retention staging"):
        resume_materialization(transfer, evidence, verify=verify, record_publication=records.append)

    assert link.readlink() == original
    assert original.read_bytes() == b"payload"
    assert other.read_bytes() == b"unowned"
    assert records == [evidence]


@pytest.mark.parametrize("change", ["ancestor", "stage", "sync", "payload"])
def test_resume_materialization_preserves_staging_when_an_entry_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    parent = tmp_path / "survivor" / "models"
    parent.mkdir(parents=True)
    link = parent / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def interrupt(evidence: TransferPublication) -> None:
        if evidence.published:
            raise OSError("interrupted")
        records.append(evidence)

    with pytest.raises(OSError, match="interrupted"):
        materialize(transfer, verify=lambda _: None, allow_copy=True, record_publication=interrupt)
    (evidence,) = records
    moved = tmp_path / "moved"
    fsync = os.fsync

    def verify(payload: Path) -> None:
        assert payload.read_bytes() == b"payload"
        if change == "ancestor":
            parent.parent.rename(moved)
            parent.parent.symlink_to(moved, target_is_directory=True)
        elif change == "stage":
            evidence.staging.rename(moved)
            evidence.staging.mkdir()

    def sync_and_swap(descriptor: int) -> None:
        fsync(descriptor)
        if moved.exists() or (evidence.staging / "payload").is_symlink():
            return
        if change == "payload":
            link.rename(moved)
            link.symlink_to(original)
        else:
            evidence.staging.rename(moved)
            evidence.staging.mkdir()

    if change in {"sync", "payload"}:
        monkeypatch.setattr(os, "fsync", sync_and_swap)

    detail = (
        "Unsupported artifact reference"
        if change == "payload"
        else "Retention staging or destination changed"
    )
    with pytest.raises(ValueError, match=detail):
        resume_materialization(transfer, evidence, verify=verify, record_publication=records.append)

    assert evidence.staging.is_dir()
    assert moved.exists()
    assert original.read_bytes() == link.read_bytes() == b"payload"
    assert len(records) == (2 if change in {"sync", "payload"} else 1)


def test_plan_preservation_orders_chains_outside_in(tmp_path: Path) -> None:
    root = tmp_path / "recipes"
    source, inner, outer = (root / name / "model.gguf" for name in ("a", "b", "c"))
    for path in (source, inner, outer):
        path.parent.mkdir(parents=True)
    source.write_bytes(b"shared payload")
    inner.symlink_to(source)
    outer.symlink_to(inner)

    plan = plan_preservation(root, (source.parent,))
    for transfer in plan.transfers:
        materialize(transfer, verify=lambda _: None, immutable=lambda _source, _consumer: True)

    assert not plan.blockers
    assert not inner.is_symlink()
    assert not outer.is_symlink()
    assert inner.stat().st_ino == outer.stat().st_ino == source.stat().st_ino


def test_materialize_keeps_user_files_independent_when_they_have_model_suffixes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recipes"
    source = root / "a/user"
    retained = root / "b/user"
    source.mkdir(parents=True)
    retained.parent.mkdir()
    (source / "data.bin").write_bytes(b"mutable user data")
    retained.symlink_to(source, target_is_directory=True)
    plan = plan_preservation(root, (source.parent,))

    materialize(plan.transfers[0], verify=lambda _: None, allow_copy=True)
    (retained / "data.bin").write_bytes(b"edited")

    assert (source / "data.bin").read_bytes() == b"mutable user data"


def test_materialize_leaves_unrelated_staging_replacement_untouched(tmp_path: Path) -> None:
    root = tmp_path / "recipes"
    source = root / "a/model.gguf"
    retained = root / "b/model.gguf"
    for folder in (source.parent, retained.parent):
        folder.mkdir(parents=True)
    source.write_bytes(b"expected")
    retained.symlink_to(source)
    transfer = plan_preservation(root, (source.parent,)).transfers[0]
    staging = retained.parent / ".lifecycle-transfer-test"

    def replace_staging(reviewed: Path) -> None:
        assert reviewed.read_bytes() == b"expected"
        staging.rename(staging.with_name("moved-staging"))
        staging.mkdir()
        (staging / "payload").write_bytes(b"unexpected")
        (staging / "other-file").write_text("keep")

    with pytest.raises(ValueError, match="staging"):
        materialize(transfer, verify=replace_staging, staging=staging, allow_copy=True)

    assert retained.is_symlink()
    assert (staging / "other-file").read_text() == "keep"
    assert (staging / "payload").read_bytes() == b"unexpected"


def test_materialize_does_not_share_model_inode_with_a_metadata_destination(tmp_path: Path) -> None:
    root = tmp_path / "recipes"
    source = root / "a/model.bin"
    retained = root / "b/config.json"
    for folder in (source.parent, retained.parent):
        folder.mkdir(parents=True)
    source.write_bytes(b"expected")
    retained.symlink_to(source)
    transfer = plan_preservation(root, (source.parent,)).transfers[0]

    materialize(transfer, verify=lambda _: None, allow_copy=True)
    retained.write_text("edited")

    assert source.read_bytes() == b"expected"


def test_plan_preservation_rejects_link_with_missing_intermediate_component(tmp_path: Path) -> None:
    root = tmp_path / "recipes"
    source = root / "a/model.gguf"
    retained = root / "b/model.gguf"
    for folder in (source.parent, retained.parent):
        folder.mkdir(parents=True)
    source.write_bytes(b"present")
    retained.symlink_to("../a/missing/../model.gguf")

    plan = plan_preservation(root, (source.parent,))

    assert not plan.transfers
    assert any(str(retained) in blocker for blocker in plan.blockers)


def test_materialize_restores_consumer_when_payload_changes_at_exchange(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    import retained_artifacts

    root = tmp_path / "recipes"
    source = root / "a/model.gguf"
    retained = root / "b/model.gguf"
    for folder in (source.parent, retained.parent):
        folder.mkdir(parents=True)
    source.write_bytes(b"expected")
    retained.symlink_to(source)
    transfer = plan_preservation(root, (source.parent,)).transfers[0]
    original = retained_artifacts._exchange
    invoked = False

    def exchange(stage_fd: int, staged: str, consumer_fd: int, name: str) -> None:
        nonlocal invoked
        if not invoked:
            invoked = True
            os.unlink(staged, dir_fd=stage_fd)
            os.symlink("not-the-verified-payload", staged, dir_fd=stage_fd)
        original(stage_fd, staged, consumer_fd, name)

    monkeypatch.setattr(retained_artifacts, "_exchange", exchange)

    with pytest.raises(ValueError, match="changed during publication"):
        materialize(transfer, verify=lambda _: None, allow_copy=True)

    assert retained.readlink() == source
    assert source.read_bytes() == b"expected"


def test_materialize_does_not_clean_unowned_entries_present_before_staging_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import retained_artifacts

    root = tmp_path / "recipes"
    source = root / "a/model.gguf"
    retained = root / "b/model.gguf"
    for folder in (source.parent, retained.parent):
        folder.mkdir(parents=True)
    source.write_bytes(b"expected")
    retained.symlink_to(source)
    transfer = plan_preservation(root, (source.parent,)).transfers[0]
    staging = retained.parent / ".lifecycle-transfer-test"
    original = retained_artifacts._directory

    def directory(path: Path | str, *, parent: int | None = None) -> object:
        if path == staging.name:
            staging.rename(staging.with_name("moved-staging"))
            staging.mkdir()
            (staging / "payload").write_bytes(b"do not delete")
        return original(path, parent=parent)

    monkeypatch.setattr(retained_artifacts, "_directory", directory)

    with pytest.raises((OSError, ValueError)):
        materialize(transfer, verify=lambda _: None, staging=staging, allow_copy=True)

    assert (staging / "payload").read_bytes() == b"do not delete"
    assert retained.readlink() == source


def test_retire_recorded_exchange_finishes_staging_for_a_vanished_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    link = tmp_path / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def fail_retirement(*_args: object) -> None:
        raise OSError("interrupted before staging retirement")

    monkeypatch.setattr(retained_artifacts, "_retire_published_exchange", fail_retirement)
    with pytest.raises(OSError, match="before staging retirement"):
        materialize(
            transfer, verify=lambda _: None, allow_copy=True, record_publication=records.append
        )
    evidence = records[-1]
    assert evidence.staging.is_dir()

    retire_recorded_exchange(evidence)

    assert not evidence.staging.exists()
    assert not link.is_symlink()
    assert link.read_bytes() == b"payload"


def _interrupted_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, TransferPublication, TransferPublication]:
    """Return the consumer plus the prepared and published records of an interrupted exchange."""
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    link = tmp_path / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def fail_retirement(*_args: object) -> None:
        raise OSError("interrupted before staging retirement")

    monkeypatch.setattr(retained_artifacts, "_retire_published_exchange", fail_retirement)
    with pytest.raises(OSError, match="before staging retirement"):
        materialize(
            transfer, verify=lambda _: None, allow_copy=True, record_publication=records.append
        )
    return link, records[0], records[-1]


def test_retire_recorded_exchange_finishes_a_stage_emptied_by_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link, prepared, published = _interrupted_retirement(tmp_path, monkeypatch)
    assert not prepared.published
    assert published.published
    monkeypatch.undo()
    (prepared.staging / "payload").unlink()

    retire_recorded_exchange(prepared)

    assert not prepared.staging.exists()
    assert not link.is_symlink()
    assert link.read_bytes() == b"payload"


def test_retire_recorded_exchange_refuses_an_unrecorded_exchange_without_its_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link, prepared, _published = _interrupted_retirement(tmp_path, monkeypatch)
    monkeypatch.undo()
    shutil.rmtree(prepared.staging)

    with pytest.raises(ValueError, match="Retention staging is missing"):
        retire_recorded_exchange(prepared)

    assert not link.is_symlink()
    assert link.read_bytes() == b"payload"


def test_retire_recorded_exchange_accepts_an_already_retired_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link, _prepared, published = _interrupted_retirement(tmp_path, monkeypatch)
    monkeypatch.undo()
    retire_recorded_exchange(published)

    retire_recorded_exchange(published)

    assert not published.staging.exists()
    assert not link.is_symlink()
    assert link.read_bytes() == b"payload"


def test_retire_recorded_exchange_refuses_a_replaced_displaced_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    original = donor / "model.gguf"
    original.write_bytes(b"payload")
    link = tmp_path / "kept.gguf"
    link.symlink_to(original)
    (transfer,) = plan_preservation(tmp_path, (donor,)).transfers
    records: list[TransferPublication] = []

    def fail_retirement(*_args: object) -> None:
        raise OSError("interrupted before staging retirement")

    monkeypatch.setattr(retained_artifacts, "_retire_published_exchange", fail_retirement)
    with pytest.raises(OSError, match="before staging retirement"):
        materialize(
            transfer, verify=lambda _: None, allow_copy=True, record_publication=records.append
        )
    evidence = records[-1]
    monkeypatch.undo()
    displaced = evidence.staging / "payload"
    foreign = donor / "unrelated.gguf"
    foreign.write_bytes(b"unrelated")
    displaced.unlink()
    displaced.symlink_to(foreign)

    with pytest.raises(ValueError, match="not the displaced reference"):
        retire_recorded_exchange(evidence)

    assert evidence.staging.is_dir()
    assert link.read_bytes() == b"payload"
