import os
from pathlib import Path
from unittest.mock import patch

import pytest
from preparation_recovery import require_no_interrupted_jobs
from removal_entries import pin_removal_entry
from removal_journal import create_deletion_journal, open_deletion_journal, read_deletions

pytestmark = pytest.mark.usefixtures("owner_only_umask")

OPERATION = "b" * 32


def test_deletion_journal_resumes_approved_entries_after_write_failure(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "recipes" / "recipe"
    target.mkdir(parents=True)
    (target / "model").write_bytes(b"model")
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)

    with create_deletion_journal(prefix, OPERATION, models, (entry,)) as journal:
        with (
            patch(
                "removal_journal.replace_private_record", side_effect=OSError("journal disk error")
            ),
            pytest.raises(OSError, match="journal disk error"),
        ):
            journal.remove_entries()
        with pytest.raises(ValueError, match="Reopen the deletion journal"):
            journal.remove_entries()

    assert not target.exists()
    assert (entry.quarantine / "model").read_bytes() == b"model"
    assert read_deletions(prefix, OPERATION).entries == (entry,)

    with open_deletion_journal(prefix, OPERATION) as journal:
        journal.remove_entries()

    assert read_deletions(prefix, OPERATION).entries[0].state == "completed"
    assert not target.exists()
    assert not entry.quarantine.exists()


def test_deletion_journal_syncs_visible_progress_before_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "artifact"
    target.mkdir(parents=True)
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)
    directory = prefix / "operations" / "removal" / OPERATION
    sync = os.fsync

    def fail_journal_sync(descriptor: int) -> None:
        if os.readlink(f"/proc/self/fd/{descriptor}") == str(directory):
            raise OSError("cannot sync deletion record")
        sync(descriptor)

    with create_deletion_journal(prefix, OPERATION, models, (entry,)) as journal:
        monkeypatch.setattr(os, "fsync", fail_journal_sync)
        with pytest.raises(OSError, match="cannot sync deletion record"):
            journal.remove_entries()

    assert read_deletions(prefix, OPERATION).entries[0].state == "detached"
    with (
        pytest.raises(OSError, match="cannot sync deletion record"),
        open_deletion_journal(prefix, OPERATION) as journal,
    ):
        journal.remove_entries()
    assert entry.quarantine.is_dir()

    monkeypatch.setattr(os, "fsync", sync)
    with open_deletion_journal(prefix, OPERATION) as journal:
        journal.remove_entries()
    assert read_deletions(prefix, OPERATION).entries[0].state == "completed"


def test_deletion_journal_does_not_publish_an_uninitialized_record(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "artifact"
    target.mkdir(parents=True)
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)

    with (
        patch("removal_journal.replace_private_record", side_effect=OSError("record interrupted")),
        pytest.raises(OSError, match="record interrupted"),
        create_deletion_journal(prefix, OPERATION, models, (entry,)),
    ):
        pytest.fail("The writer was exposed before intent was durable")

    assert not (prefix / "operations" / "removal" / OPERATION).exists()
    assert target.is_dir()
    with create_deletion_journal(prefix, OPERATION, models, (entry,)):
        assert read_deletions(prefix, OPERATION).entries == (entry,)


def test_deletion_journal_reserves_room_for_longer_final_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, retry_prefix, models = tmp_path / "prefix", tmp_path / "retry", tmp_path / "models"
    target = models / "artifact"
    target.mkdir(parents=True)
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)
    with create_deletion_journal(prefix, OPERATION, models, (entry,)):
        pass
    initial = prefix / "operations" / "removal" / OPERATION / "deletion.json"
    monkeypatch.setattr("removal_journal._MAX_BYTES", initial.stat().st_size)

    with (
        pytest.raises(ValueError, match="Deletion journal is too large"),
        create_deletion_journal(retry_prefix, OPERATION, models, (entry,)),
    ):
        pytest.fail("The journal cannot store every transition")

    assert not (retry_prefix / "operations" / "removal" / OPERATION).exists()
    assert target.is_dir()


def test_deletion_journal_refuses_to_open_a_redirected_record(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "artifact"
    target.mkdir(parents=True)
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)
    with create_deletion_journal(prefix, OPERATION, models, (entry,)):
        pass
    record = prefix / "operations" / "removal" / OPERATION / "deletion.json"
    external = tmp_path / "external"
    record.rename(external)
    record.symlink_to(external)

    with pytest.raises(OSError, match="Too many levels of symbolic links"):
        read_deletions(prefix, OPERATION)

    assert target.is_dir()
    assert external.is_file()


@pytest.mark.parametrize("entries_removed", [False, True])
def test_require_no_interrupted_jobs_blocks_writers_until_removal_is_retired(
    tmp_path: Path, entries_removed: bool
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    target = models / "artifact"
    target.mkdir(parents=True)
    info = target.lstat()
    entry = pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=0)
    with create_deletion_journal(prefix, OPERATION, models, (entry,)) as journal:
        if entries_removed:
            journal.remove_entries()

    with pytest.raises(ValueError, match=f"Removal operation {OPERATION} requires reconciliation"):
        require_no_interrupted_jobs(prefix, models)


def test_require_no_interrupted_jobs_ignores_unpublished_removal_intent(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    staged = prefix / "operations" / "removal" / f".new-{OPERATION}"
    staged.mkdir(parents=True)
    record = staged / "deletion.json"
    record.write_text("unpublished")

    require_no_interrupted_jobs(prefix, models)

    assert record.read_text() == "unpublished"


@pytest.mark.parametrize("kind", ["file", "symlink", "public directory"])
def test_require_no_interrupted_jobs_rejects_untrusted_removal_staging(
    tmp_path: Path, kind: str
) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    staged = prefix / "operations" / "removal" / f".new-{OPERATION}"
    staged.parent.mkdir(parents=True)
    if kind == "file":
        staged.write_text("not a staging directory")
    elif kind == "symlink":
        staged.symlink_to(tmp_path, target_is_directory=True)
    else:
        staged.mkdir()
        staged.chmod(0o755)

    with pytest.raises(ValueError, match="Unrecognized removal journal entry"):
        require_no_interrupted_jobs(prefix, models)


def test_require_no_interrupted_jobs_rejects_redirected_removal_registry(tmp_path: Path) -> None:
    prefix, models = tmp_path / "prefix", tmp_path / "models"
    directory = prefix / "operations" / "removal"
    directory.parent.mkdir(parents=True)
    directory.symlink_to(tmp_path / "missing", target_is_directory=True)

    with pytest.raises(ValueError, match="Redirected deletion journal directory"):
        require_no_interrupted_jobs(prefix, models)


def test_deletion_journal_rejects_out_of_order_durable_progress(tmp_path: Path) -> None:
    import json

    prefix, models = tmp_path / "prefix", tmp_path / "models"
    approved = []
    for index in range(2):
        target = models / f"artifact-{index}"
        target.mkdir(parents=True)
        info = target.lstat()
        approved.append(
            pin_removal_entry(target, (info.st_dev, info.st_ino), operation=OPERATION, index=index)
        )
    with create_deletion_journal(prefix, OPERATION, models, tuple(approved)):
        pass
    record = prefix / "operations" / "removal" / OPERATION / "deletion.json"
    content = json.loads(record.read_bytes())
    content["entries"][1]["state"] = "completed"
    record.write_text(json.dumps(content))

    with pytest.raises(ValueError, match="Invalid deletion progress"):
        read_deletions(prefix, OPERATION)

    assert all(item.path.exists() for item in approved)
