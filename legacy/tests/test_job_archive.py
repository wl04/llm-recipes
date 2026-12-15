"""Job archive preferences never mutate the job records."""

from pathlib import Path

import pytest
from job_archive import ArchivedJob, read_job_archive, save_job_archive


def test_save_job_archive_keeps_equal_ids_distinct_across_scopes(tmp_path: Path) -> None:
    identifier = "a" * 32
    first = ArchivedJob("build", tmp_path / "source-a", identifier)
    second = ArchivedJob("build", tmp_path / "source-b", identifier)
    preparation = ArchivedJob("preparation", None, identifier)
    journal = tmp_path / "operations/runtime-build" / identifier / "record.json"
    journal.parent.mkdir(parents=True)
    journal.write_text("untouched journal")

    save_job_archive(tmp_path, {first, second, preparation}, expected=frozenset())
    save_job_archive(
        tmp_path, {second, preparation}, expected=frozenset({first, second, preparation})
    )

    assert read_job_archive(tmp_path) == frozenset({second, preparation})
    assert journal.read_text() == "untouched journal"


def test_save_job_archive_rejects_stale_preferences(tmp_path: Path) -> None:
    first = ArchivedJob("preparation", None, "a" * 32)
    second = ArchivedJob("preparation", None, "b" * 32)
    save_job_archive(tmp_path, {first}, expected=frozenset())

    with pytest.raises(ValueError, match="Job archive changed"):
        save_job_archive(tmp_path, {second}, expected=frozenset())

    assert read_job_archive(tmp_path) == frozenset({first})


def test_save_job_archive_leaves_unknown_version_intact(tmp_path: Path) -> None:
    path = tmp_path / "preferences/job-archive.json"
    path.parent.mkdir()
    original = '{"schema_version":2,"jobs":[]}'
    path.write_text(original)

    with pytest.raises(ValueError, match="Unsupported job archive"):
        save_job_archive(tmp_path, set(), expected=frozenset())

    assert path.read_text() == original
