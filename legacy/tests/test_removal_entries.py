import os
from pathlib import Path

import pytest
from removal_entries import RemovalEntry, pin_removal_entry, remove_entry

pytestmark = pytest.mark.usefixtures("owner_only_umask")

OPERATION = "a" * 32


def approved(path: Path) -> RemovalEntry:
    identity = path.lstat()
    return pin_removal_entry(path, (identity.st_dev, identity.st_ino), operation=OPERATION, index=0)


def test_remove_entry_unlinks_symlinks_without_touching_their_referents(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep").write_bytes(b"keep")
    artifact = tmp_path / "artifact"
    (artifact / "nested").mkdir(parents=True)
    (artifact / "nested" / "file").write_bytes(b"remove")
    (artifact / "link").symlink_to(external, target_is_directory=True)
    entry = approved(artifact)
    writes: list[RemovalEntry] = []

    remove_entry(entry, record=writes.append)

    assert not artifact.exists()
    assert not entry.quarantine.exists()
    assert (external / "keep").read_bytes() == b"keep"
    assert [write.state for write in writes] == ["detached", "completed"]


@pytest.mark.parametrize("interruption", ["detach", "delete"])
def test_remove_entry_resumes_when_filesystem_progress_precedes_journal_update(
    tmp_path: Path, interruption: str
) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "file").write_bytes(b"remove")
    entry = approved(artifact)
    durable = [entry]

    def record(next_entry: RemovalEntry) -> None:
        if (next_entry.state, interruption) in {("detached", "detach"), ("completed", "delete")}:
            raise OSError("interrupted journal")
        durable.append(next_entry)

    with pytest.raises(OSError, match="interrupted journal"):
        remove_entry(entry, record=record)

    assert not artifact.exists()
    if interruption == "detach":
        assert (entry.quarantine / "file").read_bytes() == b"remove"
    else:
        assert not entry.quarantine.exists()

    remove_entry(durable[-1], record=durable.append)

    assert durable[-1].state == "completed"
    assert not artifact.exists()
    assert not entry.quarantine.exists()


def test_remove_entry_rejects_a_replacement_in_the_approved_slot(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    entry = approved(artifact)
    artifact.rename(tmp_path / "moved")
    artifact.mkdir()
    (artifact / "keep").write_bytes(b"keep")
    writes: list[RemovalEntry] = []

    with pytest.raises(ValueError, match="Removal entry changed"):
        remove_entry(entry, record=writes.append)

    assert not writes
    assert (artifact / "keep").read_bytes() == b"keep"
    assert not entry.quarantine.exists()


@pytest.mark.parametrize("writable", ["parent", "target"])
def test_remove_entry_refuses_detachment_when_a_directory_allows_other_writers(
    tmp_path: Path,
    writable: str,
) -> None:
    parent = tmp_path / "parent"
    artifact = parent / "artifact"
    artifact.mkdir(parents=True)
    entry = approved(artifact)
    (parent if writable == "parent" else artifact).chmod(0o775)
    writes: list[RemovalEntry] = []

    with pytest.raises(ValueError, match="permits uncoordinated writes"):
        remove_entry(entry, record=writes.append)

    assert not writes
    assert artifact.is_dir()
    assert not entry.quarantine.exists()


def test_remove_entry_keeps_replaced_quarantine_when_detachment_is_recorded(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "file").write_bytes(b"remove")
    entry = approved(artifact)
    writes: list[RemovalEntry] = []
    moved = tmp_path / "moved"

    def record(next_entry: RemovalEntry) -> None:
        writes.append(next_entry)
        entry.quarantine.rename(moved)
        entry.quarantine.mkdir()
        (entry.quarantine / "keep").write_bytes(b"keep")

    with pytest.raises(ValueError, match="Removal entry changed"):
        remove_entry(entry, record=record)

    assert [write.state for write in writes] == ["detached"]
    assert (entry.quarantine / "keep").read_bytes() == b"keep"
    assert (moved / "file").read_bytes() == b"remove"


def test_remove_entry_leaves_pending_absence_unverified(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    entry = approved(artifact)
    artifact.rmdir()
    writes: list[RemovalEntry] = []

    with pytest.raises(ValueError, match="Cannot establish removal detachment"):
        remove_entry(entry, record=writes.append)

    assert not writes


def test_remove_entry_preserves_an_owner_record_hardlink(tmp_path: Path) -> None:
    owner = tmp_path / "owner.json"
    owner.write_bytes(b"owner")
    retained = tmp_path / "independent.json"
    os.link(owner, retained)
    entry = approved(owner)
    writes: list[RemovalEntry] = []

    remove_entry(entry, record=writes.append)

    assert not owner.exists()
    assert retained.read_bytes() == b"owner"
    assert not entry.quarantine.exists()
    assert writes[-1].state == "completed"
