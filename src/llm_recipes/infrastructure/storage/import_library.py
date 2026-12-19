"""Store-local model imports, separate from the content-addressed blob store."""

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

from llm_recipes.application.contracts import Job
from llm_recipes.application.models.importing import (
    MODES,
    TRANSFER,
    ImportSource,
    Members,
    Stamp,
    read_stamp,
)
from llm_recipes.application.models.naming import Discovery
from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar, Step, canonical
from llm_recipes.infrastructure.rename import exclusive
from llm_recipes.infrastructure.storage.discovery import (
    AssetPins,
    MTPReader,
    discover_import,
    discover_imported,
)
from llm_recipes.infrastructure.storage.import_transfer import staging_path, stamp, transfer
from llm_recipes.infrastructure.storage.snapshots import snapshot_root, snapshot_source

_MARKER = "user.llm-recipes.import"
_DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or path.resolve() != path
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
    ):
        raise Problem(Reason.CHANGED, "Local model library directory was replaced")
    return info


def _available_bytes(path: Path) -> int:
    space = os.statvfs(path)
    return space.f_bavail * space.f_frsize


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _observed(path: Path, link: str) -> Stamp:
    if not link:
        return stamp(path)
    before = path.lstat()
    if not stat.S_ISLNK(before.st_mode) or str(path.readlink()) != link:
        raise Problem(Reason.CHANGED, "Imported symbolic link changed", path.name)
    identity = stamp(Path(link))
    after = path.lstat()
    if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
        raise Problem(Reason.CHANGED, "Imported symbolic link changed", path.name)
    return identity


def _sync_directory(path: Path, expected: tuple[int, int] | None = None) -> None:
    fd = os.open(path, _DIRECTORY_FLAGS)
    try:
        info = os.fstat(fd)
        if (
            path.resolve(strict=True) != path
            or not os.path.samestat(info, path.lstat())
            or (expected is not None and expected != (info.st_dev, info.st_ino))
        ):
            raise Problem(Reason.UNCERTAIN, "Import directory changed during verification")
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ImportLibrary:
    root: Path
    authorize: Callable[[], None]
    job: Callable[[str], Job]
    stage: Callable[[str, Step, Stamp, tuple[int, int]], None]
    capture: Callable[[str, Step, Stamp, tuple[int, int]], None]
    published: Callable[[str, Step, Stamp], None]
    evidence: Callable[[str], Options]
    report: Callable[[str, Step, int], None]
    registered: Callable[[Path, Stamp], bool]
    pins: AssetPins
    mtp: MTPReader

    def discover(self, paths: tuple[Path, ...]) -> Discovery:
        return discover_import(paths, pins=self.pins, mtp=self.mtp)

    def source(self, path: Path, mode: str) -> ImportSource:
        if snapshot_root(path) is not None and mode not in {"copy", "symlink"}:
            raise Problem(Reason.BLOCKED, "Pinned snapshot imports require Copy or Symlink")
        try:
            target, link_stamp = snapshot_source(path)
            if target.is_relative_to(self.root.parent):
                raise Problem(Reason.INVALID, "Import from outside the launcher data directory")
            identity = stamp(target)
            if snapshot_source(path) != (target, link_stamp):
                raise Problem(Reason.CHANGED, "Snapshot link changed during inspection")
        except OSError as exc:
            raise Problem(Reason.CHANGED, "Import source changed after inspection") from exc
        return ImportSource(target, identity, link_stamp)

    def _scope(self, directory: Path) -> None:
        self.authorize()
        if directory.parent != self.root or directory.name in {"", ".", ".."}:
            raise Problem(Reason.INVALID, "Import destination leaves the local model library")
        _directory(self.root.parent)

    def available_bytes(self, directory: Path) -> int:
        self._scope(directory)
        base = self.root if _present(self.root) else self.root.parent
        _directory(base)
        return _available_bytes(base)

    def preview(self, directory: Path, sources: tuple[Path, ...], mode: str, size: int) -> None:
        self._scope(directory)
        data = self.root.parent
        base = self.root if _present(self.root) else data
        device = _directory(base).st_dev
        if _present(directory):
            raise Problem(Reason.CONFLICT, "Import destination already exists")
        if any(path.is_relative_to(data) for path in sources):
            raise Problem(Reason.INVALID, "Import from outside the launcher data directory")
        if mode in {"move", "hard-link"}:
            for path in sources:
                identity = stamp(path)
                self._source_guard(path, identity)
                if identity[0] != device:
                    raise Problem(
                        Reason.BLOCKED,
                        "Source and library are on different filesystems; use Copy or Symlink",
                    )
        if size and size > _available_bytes(base):
            raise Problem(Reason.BLOCKED, "Not enough space for the model copy")

    def _source_guard(self, path: Path, identity: Stamp) -> None:
        if self.registered(path, identity):
            raise Problem(Reason.BLOCKED, "Source is already registered; use Copy or Symlink")

    def _create_directory(self, directory: Path, marker: bytes) -> None:
        self.root.mkdir(mode=0o700, exist_ok=True)
        info = _directory(self.root)
        parent = os.open(self.root, _DIRECTORY_FLAGS)
        pending = ".import-" + uuid4().hex
        try:
            if not os.path.samestat(os.fstat(parent), info):
                raise Problem(Reason.CHANGED, "Local model library changed")
            os.mkdir(pending, mode=0o700, dir_fd=parent)
            fd = os.open(pending, _DIRECTORY_FLAGS, dir_fd=parent)
            try:
                os.setxattr(fd, _MARKER, marker, os.XATTR_CREATE)
                os.fsync(fd)
                exclusive(parent, pending, directory.name)
                if not os.path.samestat(os.fstat(fd), _directory(directory)):
                    raise Problem(Reason.UNCERTAIN, "Import directory publication unconfirmed")
                os.fsync(parent)
            finally:
                os.close(fd)
        finally:
            os.close(parent)
        data = os.open(self.root.parent, _DIRECTORY_FLAGS)
        try:
            os.fsync(data)
        finally:
            os.close(data)

    def _confirm_directory(
        self, directory: Path, job: Job, *, create: bool = False
    ) -> tuple[int, int]:
        self._scope(directory)
        marker = canonical((job.review.store, job.id)).encode()
        if create and not _present(directory):
            self._create_directory(directory, marker)
        _directory(self.root)
        fd = os.open(directory, _DIRECTORY_FLAGS)
        try:
            info = os.fstat(fd)
            if not os.path.samestat(info, _directory(directory)):
                raise Problem(Reason.CHANGED, "Import destination directory changed")
            if os.getxattr(fd, _MARKER) != marker:
                raise Problem(Reason.UNCERTAIN, "Import destination belongs to another operation")
            return info.st_dev, info.st_ino
        finally:
            os.close(fd)

    def _inputs(self, step: Step) -> tuple[Path, Path, Stamp, str]:
        fields = dict(step.inputs)
        mode, raw = fields.get("mode"), fields.get("source")
        if not isinstance(mode, str) or mode not in MODES or not isinstance(raw, str):
            raise Problem(Reason.INVALID, "Invalid reviewed import file")
        logical, destination = Path(raw), Path(step.target)
        expected = read_stamp(fields.get("stamp"))
        blob = fields.get("blob")
        source = logical
        if blob is not None or "link_stamp" in fields:
            if not isinstance(blob, str) or snapshot_root(logical) is None:
                raise Problem(Reason.INVALID, "Invalid reviewed snapshot link")
            read_stamp(fields.get("link_stamp"))
            source = Path(blob)
        if snapshot_root(logical) is not None and mode not in {"copy", "symlink"}:
            raise Problem(Reason.INVALID, "Pinned snapshot imports require Copy or Symlink")
        if (
            logical.name != destination.name
            or logical.is_relative_to(self.root.parent)
            or source.is_relative_to(self.root.parent)
        ):
            raise Problem(Reason.INVALID, "Import file leaves approved scope")
        self._scope(destination.parent)
        return source, destination, expected, mode

    @staticmethod
    def _verify_snapshot(step: Step, source: Path) -> None:
        fields = dict(step.inputs)
        raw = fields.get("link_stamp")
        if raw is not None:
            logical = Path(str(fields["source"]))
            try:
                observed = snapshot_source(logical)
            except (OSError, Problem) as exc:
                raise Problem(Reason.CHANGED, "Snapshot link changed since approval") from exc
            if observed != (source, read_stamp(raw)):
                raise Problem(Reason.CHANGED, "Snapshot link changed since approval")

    def move_file(self, step: Step, intent: str, *, recover: bool) -> Options:
        try:
            source, destination, expected, mode = self._inputs(step)
            job = self.job(intent)
        except Problem as exc:
            if recover and exc.reason == Reason.MISSING:
                raise Problem(Reason.UNAVAILABLE, exc.detail, exc.resource, exc.remedy) from exc
            raise
        try:
            fields = dict(self.evidence(intent))
            if not recover:
                self._verify_snapshot(step, source)
            if recover and not _present(destination.parent):
                proof = self._no_directory_proof(source, destination, expected, fields)
            else:
                proof = self._check_transfer(
                    source, destination, expected, mode, step, intent, job, fields, recover=recover
                )
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                raise Problem(Reason.UNCERTAIN, "Import publication cannot be confirmed") from exc
            raise
        except OSError as exc:
            raise Problem(
                Reason.UNCERTAIN, "Check import source and destination before retry"
            ) from exc
        if not proof:
            if recover:
                raise Problem(Reason.MISSING, "Import file was not published")
            raise Problem(Reason.UNCERTAIN, "Import publication cannot be confirmed")
        return proof

    @staticmethod
    def _no_directory_proof(
        source: Path,
        destination: Path,
        expected: Stamp,
        fields: dict[str, Scalar],
    ) -> Options:
        if (
            fields
            or not _present(source)
            or stamp(source) != expected
            or _present(destination.parent)
        ):
            raise Problem(Reason.UNCERTAIN, "Import directory missing during recovery")
        return ()

    def _check_transfer(
        self,
        source: Path,
        destination: Path,
        expected: Stamp,
        mode: str,
        step: Step,
        intent: str,
        job: Job,
        fields: dict[str, Scalar],
        *,
        recover: bool,
    ) -> Options:
        directory = self._confirm_directory(destination.parent, job, create=not recover)
        captured = None
        if "capture" in fields:
            captured = read_stamp(fields["capture"])
            if mode != "move" or fields.get("directory") != canonical(directory):
                raise Problem(Reason.UNCERTAIN, "Move capture directory changed")
        if not recover:
            if mode in {"move", "hard-link"}:
                self._source_guard(source, expected)
            last = 0.0
            next_check = 0.0
            stopped = False

            def report(count: int) -> None:
                nonlocal last
                now = monotonic()
                if now - last >= 0.25 or count == expected[2]:
                    self.report(intent, step, count)
                    last = now

            def record_stage(identity: Stamp) -> None:
                self._verify_snapshot(step, source)
                if self._confirm_directory(destination.parent, job) != directory:
                    raise Problem(Reason.CHANGED, "Import directory changed before publication")
                if mode in {"move", "hard-link"}:
                    self._source_guard(source, expected)
                self.stage(intent, step, identity, directory)
                self._verify_snapshot(step, source)

            def record_capture(identity: Stamp) -> None:
                if self._confirm_directory(destination.parent, job) != directory:
                    raise Problem(Reason.CHANGED, "Import directory changed during Move capture")
                self.capture(intent, step, identity, directory)

            def cancelled() -> bool:
                nonlocal next_check, stopped
                now = monotonic()
                if now >= next_check:
                    stopped = self.job(intent).cancel_requested
                    next_check = now + 0.25
                return stopped

            transfer(
                source,
                destination,
                expected,
                mode,
                cancelled=cancelled,
                progress=report,
                stage=record_stage,
                published=lambda identity: self.published(intent, step, identity),
                record_capture=record_capture,
                directory=directory,
                captured=captured,
            )
            fields = dict(self.evidence(intent))
        proof = self._transfer_proof(source, destination, expected, mode, directory, fields)
        if self._confirm_directory(destination.parent, job) != directory:
            raise Problem(Reason.UNCERTAIN, "Import directory changed during verification")
        return proof

    @staticmethod
    def _transfer_proof(
        source: Path,
        destination: Path,
        expected: Stamp,
        mode: str,
        directory: tuple[int, int],
        fields: dict[str, Scalar],
    ) -> Options:
        present = _present(destination)
        pending = staging_path(destination, mode) if mode in {"move", "copy"} else None
        if fields and fields.get("directory") != canonical(directory):
            raise Problem(Reason.UNCERTAIN, "Import evidence directory does not match")
        if "published" in fields and not present:
            raise Problem(Reason.UNCERTAIN, "Recorded import publication is missing")
        if pending is not None and _present(pending):
            raw = fields.get("capture")
            if mode != "move" or present or raw is None or _present(source):
                raise Problem(Reason.UNCERTAIN, "Inspect retained import staging", str(pending))
            captured = read_stamp(raw)
            if captured[:4] != expected[:4] or stamp(pending) != captured:
                raise Problem(Reason.UNCERTAIN, "Move quarantine identity changed", str(pending))
            return (("capture", canonical(captured)), ("directory", canonical(directory)))
        if not present:
            if "capture" not in fields and _present(source) and stamp(source) == expected:
                return ()
            raise Problem(Reason.UNCERTAIN, "Import file and source cannot be verified")
        raw = fields.get("capture", fields.get("stage"))
        if raw is None:
            raise Problem(Reason.UNCERTAIN, "No durable evidence of import publication")
        staged = read_stamp(raw)
        link = str(source) if mode == "symlink" else ""
        actual = _observed(destination, link)
        published = fields.get("published")
        if published is None and mode != "symlink":
            raise Problem(Reason.UNCERTAIN, "No exact receipt for published file", str(destination))
        if (
            actual[:4] != staged[:4]
            or (published is not None and actual != read_stamp(published))
            or (mode == "copy" and actual[2] != expected[2])
            or (mode != "copy" and staged[:4] != expected[:4])
            or (mode == "move" and _present(source))
            or (mode == "hard-link" and stamp(source) != actual)
            or (mode == "symlink" and actual != expected)
        ):
            raise Problem(Reason.UNCERTAIN, "Imported file does not match the recorded effect")
        if published is None:
            # Symlink creation does not change the source stamp.
            _sync_directory(destination.parent, directory)
            if _observed(destination, link) != actual:
                raise Problem(Reason.UNCERTAIN, "Import publication changed during verification")
        return (("stamp", canonical(actual)),)

    def verify_remaining(self, job: Job) -> None:
        """Validate prior effects and untouched inputs without replaying the import."""
        try:
            for step, progress in zip(job.review.steps, job.progress, strict=True):
                if step.kind != TRANSFER:
                    continue
                source, destination, expected, mode = self._inputs(step)
                if _present(destination.parent):
                    self._confirm_directory(destination.parent, job)
                evidence = dict(progress.outputs)
                if progress.state == "unstarted" and "capture" in evidence:
                    directory = self._confirm_directory(destination.parent, job)
                    observed = self._transfer_proof(
                        source, destination, expected, mode, directory, evidence
                    )
                    if observed != progress.outputs:
                        raise Problem(Reason.CHANGED, "Move capture changed before Resume")
                    self._source_guard(source, expected)
                    continue
                if progress.state == "succeeded":
                    actual = _observed(destination, str(source) if mode == "symlink" else "")
                    if actual != read_stamp(dict(progress.outputs).get("stamp")):
                        raise Problem(Reason.CHANGED, "Published import file changed")
                    if mode == "move" and _present(source):
                        raise Problem(Reason.CHANGED, "Moved source path was reused")
                    continue
                self._verify_snapshot(step, source)
                pending = staging_path(destination, mode) if mode in {"move", "copy"} else None
                if (
                    progress.state != "unstarted"
                    or _present(destination)
                    or (pending is not None and _present(pending))
                    or stamp(source) != expected
                ):
                    raise Problem(Reason.CHANGED, "Remaining import files changed")
                if mode in {"move", "hard-link"}:
                    self._source_guard(source, expected)
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Could not verify the remaining import") from exc

    def observed(self, directory: Path, members: Members) -> Discovery:
        self._scope(directory)
        try:
            before = _directory(directory)
            observed = tuple(_observed(directory / name, target) for name, target in members)
            result = discover_imported(directory, members, pins=self.pins, mtp=self.mtp)
            after = _directory(directory)
            if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                raise Problem(Reason.CHANGED, "Imported model directory changed")
            if observed != tuple(_observed(directory / name, target) for name, target in members):
                raise Problem(Reason.CHANGED, "Imported model file changed")
        except FileNotFoundError as exc:
            raise Problem(Reason.MISSING, "Imported model file or link target missing") from exc
        except PermissionError as exc:
            raise Problem(Reason.DENIED, "Imported model file inaccessible") from exc
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Could not inspect imported model files") from exc
        else:
            return result

    def check_receipts(self, directory: Path, job: Job, members: Members) -> None:
        try:
            self._confirm_directory(directory, job)
            expected = tuple(directory / name for name, _ in members)
            steps = tuple(
                (Path(step.target), progress)
                for step, progress in zip(job.review.steps, job.progress, strict=True)
                if step.kind == TRANSFER
            )
            if tuple(path for path, _ in steps) != expected:
                raise Problem(Reason.UNCERTAIN, "Model file set differs from the approved import")
            for (path, progress), (_, link) in zip(steps, members, strict=True):
                if progress.state != "succeeded" or _observed(path, link) != read_stamp(
                    dict(progress.outputs).get("stamp")
                ):
                    raise Problem(
                        Reason.UNCERTAIN, "Imported model file changed before registration"
                    )
        except OSError as exc:
            raise Problem(Reason.UNCERTAIN, "Could not confirm import receipts") from exc
