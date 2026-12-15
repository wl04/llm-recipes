"""Ownership evidence for terminal preparation history and standalone build logs."""

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from lifecycle_locks import conflicting_flock
from preparation_jobs import read_job, read_worker_result
from private_records import read_bounded_record, replace_private_record
from removal_entries import EntryIdentity, has_safe_directory_permissions
from runtime_build_jobs import BuildScope, read_runtime_build

HistoryFiles = tuple[tuple[str, str], ...]


def _signature(info: os.stat_result) -> str:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise ValueError("Unconfirmed private job history file")
    fields = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def seal_log(directory: Path, name: str, descriptor: int) -> None:
    """Bind the exclusively created log descriptor and completed worker result to this job."""
    os.fsync(descriptor)
    parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        receipt = {
            "directory": str(directory),
            "name": name,
            "log": _signature(os.fstat(descriptor)),
            "exit": _signature((directory / f"{name}.exit").lstat()),
        }
        replace_private_record(parent, f"{name}.log.json", json.dumps(receipt).encode())
    finally:
        os.close(parent)


def _check_log(directory: Path, name: str) -> None:
    try:
        receipt = json.loads(read_bounded_record(directory / f"{name}.log.json"))
    except (FileNotFoundError, ValueError) as error:
        raise ValueError(
            f"Missing log ownership proof for {name}; keep retry and rollback evidence"
        ) from error
    if receipt != {
        "directory": str(directory),
        "name": name,
        "log": _signature((directory / f"{name}.log").lstat()),
        "exit": _signature((directory / f"{name}.exit").lstat()),
    }:
        raise ValueError(f"Changed log or exit evidence: {name}")


def _private_directory(path: Path) -> None:
    if path.resolve(strict=True) != path or not has_safe_directory_permissions(path.lstat()):
        raise ValueError(f"Unconfirmed job history directory: {path}")


def preparation_files(directory: Path) -> HistoryFiles:
    _private_directory(directory)
    return tuple(sorted((item.name, _signature(item.lstat())) for item in directory.iterdir()))


def preparation_proof(files: HistoryFiles) -> str:
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def build_log_proof(path: Path) -> str:
    # Rename to quarantine changes ctime. Verify contents as well as the pinned inode.
    info = path.lstat()
    _signature(info)
    with path.open("rb") as stream:
        if _signature(os.fstat(stream.fileno())) != _signature(info):
            raise ValueError("Build log changed during review")
        digest = hashlib.file_digest(stream, "sha256")
    digest.update(repr((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)).encode())
    return digest.hexdigest()


@dataclass(frozen=True)
class TerminalHistory:
    prefix: Path
    identifier: str
    build: BuildScope | None = None
    attempt: str | None = None

    @property
    def path(self) -> Path:
        if self.build is None:
            return self.prefix / "operations/preparation" / self.identifier
        if self.attempt is None:
            raise ValueError("No build attempt was selected")
        return self.build.job_directory(self.identifier) / self.attempt / "build.log"

    @property
    def writer(self) -> Path:
        if self.build is None:
            return self.prefix / "locks/operations" / f"{self.identifier}.lock"
        return self.build.job_directory(self.identifier) / ".writer.lock"

    def review(self, *, locked: bool = False) -> tuple[str, int, HistoryFiles]:
        path = self.path
        _private_directory(path.parent)
        if not locked and conflicting_flock({self.writer: True}):
            raise ValueError("Job history writer is active")
        if self.build is not None:
            _, job = read_runtime_build(self.build, self.identifier)
            if job.attempt != self.attempt or job.state != "succeeded":
                raise ValueError("Keep unfinished or retryable build history")
            _check_log(path.parent, "build")
            return build_log_proof(path), path.stat().st_size, ()

        files = preparation_files(path)
        record = read_job(path)
        if record.state != "completed" or record.pinned_build is not None:
            raise ValueError("Keep preparation history for retry, publication or recovery")
        expected = {"record.json"}
        for stage in record.stages:
            if stage.process is None:
                continue
            _check_log(path, stage.name)
            if read_worker_result(path, stage.name) != "0":
                raise ValueError("Unconfirmed preparation result")
            expected.update(f"{stage.name}.{suffix}" for suffix in ("log", "log.json", "exit"))
        if set(dict(files)) != expected or preparation_files(path) != files:
            raise ValueError("Unowned or changed preparation history")
        size = sum((path / name).stat().st_size for name in expected)
        return preparation_proof(files), size, files


def remove_preparation_files(path: Path, identity: EntryIdentity, approved: HistoryFiles) -> None:
    """Resume an exact subset, keeping the record until every log and exit receipt is gone."""
    current = preparation_files(path)
    if not set(current).issubset(approved):
        raise ValueError("Preparation quarantine changed")
    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if EntryIdentity.observe(os.fstat(descriptor)) != identity:
            raise ValueError("Preparation quarantine was replaced")
        for name, signature in sorted(current, key=lambda item: item[0] == "record.json"):
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if _signature(info) != signature or info.st_dev != identity.device:
                raise ValueError("Preparation file changed during cleanup")
            os.unlink(name, dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
