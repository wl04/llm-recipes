"""Versioned preferences for hiding finished jobs without deleting evidence."""

import json
import os
import re
from collections.abc import Set
from dataclasses import dataclass
from pathlib import Path

from lifecycle_locks import file_guard
from private_records import MAX_METADATA_BYTES, read_bounded_record, replace_private_record

ARCHIVE_FILENAME = "job-archive.json"


@dataclass(frozen=True)
class ArchivedJob:
    kind: str
    checkout: Path | None
    identifier: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z-]{0,31}", self.kind) or not re.fullmatch(
            r"[0-9a-f]{32}", self.identifier
        ):
            raise ValueError("Invalid archived job identity")
        if self.checkout is not None and (
            not self.checkout.is_absolute() or ".." in self.checkout.parts
        ):
            raise ValueError("Invalid archived job checkout")


def read_job_archive(prefix: Path) -> frozenset[ArchivedJob]:
    """Read the prefix-scoped archive, independent of execution journals."""
    try:
        value = json.loads(read_bounded_record(prefix / "preferences" / ARCHIVE_FILENAME))
    except FileNotFoundError:
        return frozenset()
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
        or not isinstance(value.get("jobs"), list)
    ):
        raise ValueError("Unsupported job archive")
    jobs: set[ArchivedJob] = set()
    for entry in value["jobs"]:
        if not isinstance(entry, dict) or set(entry) != {"kind", "checkout", "id"}:
            raise ValueError("Invalid archived job entry")
        kind, checkout, identifier = entry["kind"], entry["checkout"], entry["id"]
        if (
            not isinstance(kind, str)
            or not isinstance(identifier, str)
            or (checkout is not None and not isinstance(checkout, str))
        ):
            raise ValueError("Invalid archived job entry")
        job = ArchivedJob(kind, Path(checkout) if checkout is not None else None, identifier)
        if job in jobs:
            raise ValueError("Duplicate archived job")
        jobs.add(job)
    return frozenset(jobs)


def save_job_archive(
    prefix: Path, jobs: Set[ArchivedJob], *, expected: frozenset[ArchivedJob]
) -> None:
    """Replace the archive only if it still matches the reviewed preferences."""
    entries = [
        {
            "kind": job.kind,
            "checkout": str(job.checkout) if job.checkout else None,
            "id": job.identifier,
        }
        for job in sorted(jobs, key=lambda job: (job.kind, str(job.checkout), job.identifier))
    ]
    content = (json.dumps({"schema_version": 1, "jobs": entries}, indent=2) + "\n").encode()
    if len(content) > MAX_METADATA_BYTES:
        raise ValueError("Job archive is too large")
    directory = prefix / "preferences"
    with file_guard(directory / "job-archive.lock", exclusive=True):
        if read_job_archive(prefix) != expected:
            raise ValueError("Job archive changed. Reopen the review.")
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            replace_private_record(descriptor, ARCHIVE_FILENAME, content)
        finally:
            os.close(descriptor)
