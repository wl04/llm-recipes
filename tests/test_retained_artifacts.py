from pathlib import Path

import pytest
from retained_artifacts import TransferPublication, materialize, plan_preservation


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
    import os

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
