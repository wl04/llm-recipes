"""Preserve dependencies into departing recipe trees before any deletion."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import shutil
import stat
import tempfile
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from model_artifacts import (
    PAYLOAD_SUFFIXES,
    FileClaim,
    FileRecord,
    sha256,
    stage_payload,
    verify_file_record,
)


@dataclass(frozen=True)
class Identity:
    device: int
    inode: int
    mode: int
    mtime_ns: int
    size: int

    @classmethod
    def observe(cls, path: Path) -> Identity:
        return cls.from_stat(path.lstat())

    @classmethod
    def from_stat(cls, result: os.stat_result) -> Identity:
        return cls(result.st_dev, result.st_ino, result.st_mode, result.st_mtime_ns, result.st_size)


@dataclass(frozen=True)
class Transfer:
    hops: int
    link: Path
    source: Path
    original_target: Path
    link_identity: Identity
    entries: tuple[tuple[Path, Identity], ...]
    logical_bytes: int
    share_payloads: bool


@dataclass(frozen=True)
class PreservationPlan:
    transfers: tuple[Transfer, ...]
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class TransferPublication:
    link: Path
    previous_link: Identity
    staging: Path
    staging_identity: tuple[int, int]
    entries: tuple[tuple[Path, Identity], ...]
    published: bool


def _within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _raise(error: OSError) -> None:
    raise error


def _walk(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    for folder, directories, filenames in root.walk(on_error=_raise):
        directories.sort()
        filenames.sort()
        yield folder, directories, filenames


def _trace(path: Path, departing: tuple[Path, ...]) -> tuple[Path, bool, int]:
    """Follow components in filesystem order, including dependency paths before '..'."""
    current = Path(path.anchor)
    remaining = deque(path.parts[1:])
    through_departing = False
    hops = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            current = current.parent
            continue
        current /= part
        through_departing |= _within(current, departing)
        if stat.S_ISLNK(current.lstat().st_mode):
            hops += 1
            if hops > 40:
                raise ValueError(f"Cyclic or excessive artifact redirections: {path}")
            target = current.readlink()
            if target.is_absolute():
                current = Path(target.anchor)
                remaining.extendleft(reversed(target.parts[1:]))
            else:
                current = current.parent
                remaining.extendleft(reversed(target.parts))
    return current, through_departing, hops


def _entries(source: Path) -> tuple[tuple[Path, Identity], ...]:
    identity = Identity.observe(source)
    if stat.S_ISREG(identity.mode):
        return ((Path(), identity),)
    if not stat.S_ISDIR(identity.mode):
        raise ValueError(f"Unsupported artifact reference source: {source}")
    paths = [(Path(), identity)]
    for folder, directories, filenames in _walk(source):
        for name in (*directories, *filenames):
            path = folder / name
            entry = Identity.observe(path)
            if entry.device != identity.device or not (
                stat.S_ISREG(entry.mode) or stat.S_ISDIR(entry.mode)
            ):
                raise ValueError(f"Unsupported artifact inside linked directory: {path}")
            paths.append((path.relative_to(source), entry))
    return tuple(paths)


def plan_preservation(root: Path, departing: tuple[Path, ...]) -> PreservationPlan:
    """Find symlink consumers in a managed root; existing hard links need no transfer."""
    if not departing:
        return PreservationPlan((), ())
    if not root.is_absolute() or root != root.resolve():
        raise ValueError(f"Redirected or relative consumer root: {root}")
    try:
        info = root.lstat()
    except FileNotFoundError:
        return PreservationPlan((), ())
    except OSError as error:
        return PreservationPlan((), (f"Cannot inspect consumer root: {root}: {error}",))
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Not a real consumer directory: {root}")
    if not stat.S_ISDIR(info.st_mode):
        return PreservationPlan((), (f"Not a real consumer directory: {root}",))
    transfers: list[Transfer] = []
    blockers: list[str] = []
    try:
        for folder, directories, filenames in _walk(root):
            leftovers = [name for name in directories if name.startswith(".lifecycle-transfer-")]
            blockers.extend(f"Unresolved transfer staging: {folder / name}" for name in leftovers)
            directories[:] = [name for name in directories if name not in leftovers]
            directories[:] = [name for name in directories if not _within(folder / name, departing)]
            for name in filenames:
                link = folder / name
                if not link.is_symlink():
                    continue
                try:
                    source, dependent, hops = _trace(link, departing)
                    if not dependent:
                        if not source.is_relative_to(root) and source.is_dir():
                            raise ValueError(f"Unresolved external directory: {source}")
                        continue
                    if not _within(source, departing):
                        raise ValueError(f"Reference crosses removal boundary: {link}")
                    if not link.samefile(source):
                        raise ValueError(f"Reference does not resolve to its donor: {link}")
                    entries = _entries(source)
                    shared = (
                        not {"input", "output", "user"}.intersection(
                            (
                                *link.relative_to(root).parts,
                                *source.relative_to(root).parts,
                            )
                        )
                        if source.is_relative_to(root)
                        else False
                    )
                    transfers.append(
                        Transfer(
                            hops,
                            link,
                            source,
                            link.readlink(),
                            Identity.observe(link),
                            entries,
                            sum(entry.size for _, entry in entries if stat.S_ISREG(entry.mode)),
                            shared,
                        )
                    )
                except (OSError, ValueError, RuntimeError) as error:
                    blockers.append(f"Cannot preserve {link}: {error}")
    except OSError as error:
        blockers.append(f"Cannot inspect retained paths: {error}")
    ordered = sorted(transfers, key=lambda transfer: -transfer.hops)
    return PreservationPlan(tuple(ordered), tuple(blockers))


def _exchange(a_fd: int, a: str, b_fd: int, b: str) -> None:
    # renameat2 can replace a directory symlink with a directory in one operation.
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "Atomic directory transfer is unavailable")
    exchange = 2
    if renameat2(a_fd, os.fsencode(a), b_fd, os.fsencode(b), exchange) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(b))


def _validate_transfer(transfer: Transfer) -> None:
    link, source = transfer.link, transfer.source
    if (
        link.parent != link.parent.resolve()
        or source != source.resolve()
        or Identity.observe(link) != transfer.link_identity
        or link.readlink() != transfer.original_target
        or link.resolve(strict=True) != source
        or not link.samefile(source)
        or _entries(source) != transfer.entries
    ):
        raise ValueError(f"Artifact reference changed: {link}")


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _same_directory(descriptor: int, path: Path) -> bool:
    try:
        pinned, named = os.fstat(descriptor), path.lstat()
    except FileNotFoundError:
        return False
    return (pinned.st_dev, pinned.st_ino) == (named.st_dev, named.st_ino)


def _stage(
    transfer: Transfer,
    staged: Path,
    *,
    allow_copy: bool,
    immutable: Callable[[Path, Path], bool],
) -> None:
    directories: list[tuple[Path, Path]] = []
    for relative, expected in transfer.entries:
        source, dest = transfer.source / relative, staged / relative
        if stat.S_ISDIR(expected.mode):
            dest.mkdir()
            directories.append((source, dest))
            continue
        digest = sha256(source)
        consumer = transfer.link / relative
        share = (
            transfer.share_payloads
            and source.suffix in PAYLOAD_SUFFIXES
            and consumer.suffix in PAYLOAD_SUFFIXES
            and not {"input", "output", "user"}.intersection(relative.parts[:-1])
            and immutable(source, consumer)
        )
        stage_payload(source, dest, expected.size, allow_copy=allow_copy, share_inode=share)
        actual = dest.lstat()
        if (actual.st_dev, actual.st_ino) != (expected.device, expected.inode):
            shutil.copystat(source, dest)
        if dest.is_symlink() or sha256(dest) != digest:
            raise ValueError(f"Artifact digest changed during materialization: {source}")
        _sync(dest)
    for source_dir, dest_dir in reversed(directories):
        shutil.copystat(source_dir, dest_dir)
        _sync(dest_dir)


def pin_transfer_inventory(
    transfer: Transfer,
    consumer_root: Path,
    sources: Iterable[Mapping[str, FileClaim | FileRecord]],
) -> dict[str, FileClaim]:
    """Require compatible pins covering every transferred file before staging."""
    if (
        not consumer_root.is_absolute()
        or ".." in consumer_root.parts
        or not transfer.link.is_relative_to(consumer_root)
    ):
        raise ValueError(f"Retention transfer is outside its consumer: {transfer.link}")
    offset = transfer.link.relative_to(consumer_root)
    files = {
        (offset / name).as_posix(): info.size
        for name, info in transfer.entries
        if stat.S_ISREG(info.mode)
    }
    if not files:
        raise ValueError(f"Empty retained file inventory: {transfer.link}")
    pinned: dict[str, FileClaim] = {}
    for records in sources:
        for name, record in records.items():
            relative = Path(name)
            location = consumer_root / relative
            if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != name:
                raise ValueError(f"Invalid retained file record: {location}")
            if not relative.is_relative_to(offset):
                continue
            if name not in files:
                raise ValueError(f"Missing recorded retained file: {location}")
            pinned[name] = _merge_claim(location, pinned.get(name), record)
    if missing := sorted(files.keys() - pinned.keys()):
        raise ValueError(f"Unrecorded retained file: {consumer_root / missing[0]}")
    for name, claim in pinned.items():
        if "size" in claim and claim["size"] != files[name]:
            path = consumer_root / name
            raise ValueError(f"Retained file size differs from planned payload: {path}")
    return dict(sorted(pinned.items()))


def _merge_claim(
    location: Path, previous: FileClaim | None, record: FileClaim | FileRecord
) -> FileClaim:
    digest = record["sha256"]
    size = record.get("size")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"Invalid retained file checksum: {location}")
    if "size" in record and (type(size) is not int or size <= 0):
        raise ValueError(f"Invalid retained file size: {location}")
    if previous is not None:
        previous_size = previous.get("size")
        if previous["sha256"] != digest or (
            previous_size is not None and size is not None and previous_size != size
        ):
            raise ValueError(f"Conflicting retained claims: {location}")
        if size is None:
            size = previous_size
    return {"sha256": digest} if size is None else {"sha256": digest, "size": size}


def verify_transfer_inventory(
    transfer: Transfer,
    payload: Path,
    consumer_root: Path,
    records: Mapping[str, FileClaim | FileRecord],
) -> None:
    """Check a descriptor-backed payload against pinned claims at its consumer paths."""
    pinned = pin_transfer_inventory(transfer, consumer_root, (records,))
    offset = transfer.link.relative_to(consumer_root)
    entries = _entries(payload)
    expected_shape = [(name, stat.S_IFMT(info.mode)) for name, info in transfer.entries]
    if [(name, stat.S_IFMT(info.mode)) for name, info in entries] != expected_shape:
        raise ValueError(f"Retention payload layout differs from the plan: {transfer.link}")
    for name, info in entries:
        if stat.S_ISREG(info.mode):
            verify_file_record(payload / name, pinned[(offset / name).as_posix()], verify=True)
    if _entries(payload) != entries:
        raise ValueError(f"Retention payload changed during verification: {transfer.link}")


def materialize(
    transfer: Transfer,
    *,
    verify: Callable[[Path], None],
    immutable: Callable[[Path, Path], bool] = lambda _source, _consumer: False,
    allow_copy: bool = False,
    staging: Path | None = None,
    record_publication: Callable[[TransferPublication], None] | None = None,
) -> None:
    """Replace a retained symlink with verified bytes while leaving its donor untouched.

    The caller holds writer guards and validates the staged consumer contract through
    the descriptor-backed path. Only explicitly certified immutable endpoints share an inode.
    An interrupted publication callback leaves the donor intact. After exchange, the old
    link is retained in staging until the callback accepts the synced publication evidence.
    """
    _validate_transfer(transfer)
    parent = transfer.link.parent
    with _directory(parent) as parent_fd:
        if not _same_canonical_directory(parent_fd, parent):
            raise ValueError(f"Retention destination changed: {parent}")
        pinned_parent = Path(f"/proc/self/fd/{parent_fd}")
        if staging is None:
            try:
                created = Path(tempfile.mkdtemp(prefix=".lifecycle-transfer-", dir=pinned_parent))
            except OSError as error:
                raise OSError(
                    error.errno, "Cannot create retention staging", str(parent)
                ) from error
            staging = parent / created.name
        elif staging.parent == parent and staging.name.startswith(".lifecycle-transfer-"):
            try:
                os.mkdir(staging.name, mode=0o700, dir_fd=parent_fd)
            except OSError as error:
                raise OSError(
                    error.errno, "Cannot reserve retention staging", str(staging)
                ) from error
        else:
            raise ValueError(f"Invalid retention staging path: {staging}")
        with _directory(staging.name, parent=parent_fd) as stage_fd:
            _publish(
                transfer,
                staging,
                parent_fd,
                stage_fd,
                verify,
                immutable,
                allow_copy,
                record_publication,
            )


@contextmanager
def _pin_entry(directory: int, name: str, expected: Identity) -> Iterator[int]:
    descriptor = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
    try:
        if Identity.from_stat(os.fstat(descriptor)) != expected:
            raise ValueError(f"Storage entry changed: {name}")
        yield descriptor
    finally:
        os.close(descriptor)


def _checked_exchange(
    transfer: Transfer,
    parent_fd: int,
    stage_fd: int,
    expected: tuple[tuple[Path, Identity], ...],
) -> None:
    name = transfer.link.name
    published = Path(f"/proc/self/fd/{parent_fd}") / name
    displaced = Path(f"/proc/self/fd/{stage_fd}/payload")
    with (
        _pin_entry(parent_fd, name, transfer.link_identity),
        _pin_entry(stage_fd, "payload", expected[0][1]),
    ):
        _exchange(stage_fd, "payload", parent_fd, name)
        try:
            if (
                Identity.observe(displaced) != transfer.link_identity
                or _entries(published) != expected
            ):
                raise ValueError("Exchanged identities do not match the transfer")
        except (OSError, ValueError) as error:
            if Identity.observe(displaced) == transfer.link_identity:
                _exchange(stage_fd, "payload", parent_fd, name)
                os.fsync(stage_fd)
                os.fsync(parent_fd)
            raise ValueError(
                f"Artifact reference changed during publication: {transfer.link}"
            ) from error


def resume_materialization(
    transfer: Transfer,
    evidence: TransferPublication,
    *,
    verify: Callable[[Path], None],
    record_publication: Callable[[TransferPublication], None],
) -> None:
    """Finish a recorded exchange under writer guards without staging new bytes."""
    parent = transfer.link.parent
    staging = evidence.staging
    if (
        evidence.link != transfer.link
        or evidence.previous_link != transfer.link_identity
        or staging.parent != parent
        or not staging.name.startswith(".lifecycle-transfer-")
        or not transfer.link.is_absolute()
        or parent.resolve(strict=True) != parent
        or not evidence.entries
    ):
        raise ValueError(f"Invalid retention recovery evidence: {transfer.link}")

    with _directory(parent) as parent_fd, ExitStack() as stack:
        entry = Path(f"/proc/self/fd/{parent_fd}") / transfer.link.name
        if not _same_canonical_directory(parent_fd, parent):
            raise ValueError(f"Retention destination changed: {parent}")
        try:
            stage_fd = stack.enter_context(_directory(staging.name, parent=parent_fd))
        except FileNotFoundError:
            stage_fd = None
        if stage_fd is None:
            _verify_retired_exchange(entry, evidence, parent_fd, verify)
            return

        stage_info = os.fstat(stage_fd)
        if (stage_info.st_dev, stage_info.st_ino) != evidence.staging_identity:
            raise ValueError(f"Retention staging changed: {staging}")
        names = _stage_contents(stage_fd, staging)
        if names != ["payload"] and (names or not evidence.published):
            raise ValueError(f"Unrecognized retention staging: {staging}")
        displaced = Path(f"/proc/self/fd/{stage_fd}") / "payload"
        if not evidence.published and _retains_original_link(entry, transfer):
            _verify_recovered_payload(displaced, evidence.entries, verify)
            _validate_transfer(transfer)
            _check_exchange_directories(parent_fd, stage_fd, staging)
            if _stage_contents(stage_fd, staging) != names:
                raise ValueError(f"Unrecognized retention staging: {staging}")
            _checked_exchange(transfer, parent_fd, stage_fd, evidence.entries)
        else:
            _verify_recovered_payload(entry, evidence.entries, verify)
        os.fsync(stage_fd)
        os.fsync(parent_fd)
        _check_published_exchange(transfer, evidence, parent_fd, stage_fd, names)
        if not evidence.published:
            record_publication(replace(evidence, published=True))
            _check_published_exchange(transfer, evidence, parent_fd, stage_fd, names)
        _retire_published_exchange(transfer, evidence, parent_fd, stage_fd, names)


def _check_published_exchange(
    transfer: Transfer,
    evidence: TransferPublication,
    parent_fd: int,
    stage_fd: int,
    names: list[str],
) -> None:
    _check_exchange_directories(parent_fd, stage_fd, evidence.staging)
    entry = Path(f"/proc/self/fd/{parent_fd}") / transfer.link.name
    displaced = Path(f"/proc/self/fd/{stage_fd}") / "payload"
    if (
        _entries(entry) != evidence.entries
        or _stage_contents(stage_fd, evidence.staging) != names
        or (names and not _retains_original_link(displaced, transfer))
    ):
        raise ValueError(f"Published retention entries changed: {transfer.link}")


def _retire_published_exchange(
    transfer: Transfer,
    evidence: TransferPublication,
    parent_fd: int,
    stage_fd: int,
    names: list[str],
) -> None:
    if names:
        displaced = Path(f"/proc/self/fd/{stage_fd}") / "payload"
        displaced.unlink()
        os.fsync(stage_fd)
        _check_published_exchange(transfer, evidence, parent_fd, stage_fd, [])
    _remove_empty_stage(parent_fd, stage_fd, evidence.staging)
    _check_retired_exchange(evidence, parent_fd)


def retire_recorded_exchange(evidence: TransferPublication) -> None:
    """Finish retiring staging whose recorded payload is already published at the consumer."""
    staging = evidence.staging
    if not evidence.entries:
        raise ValueError(f"Retention recovery evidence has no payload entries: {evidence.link}")
    if (
        not staging.name.startswith(".lifecycle-transfer-")
        or staging.parent != evidence.link.parent
    ):
        raise ValueError(f"Invalid retention staging recovery path: {staging}")
    with _directory(staging.parent) as parent_fd:
        try:
            stage_fd = os.open(
                staging.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
        except FileNotFoundError:
            _verify_retired_exchange(
                Path(f"/proc/self/fd/{parent_fd}") / evidence.link.name,
                evidence,
                parent_fd,
                lambda _path: None,
            )
            return
        try:
            stage_info = os.fstat(stage_fd)
            if (stage_info.st_dev, stage_info.st_ino) != evidence.staging_identity:
                raise ValueError(f"Retention staging changed: {staging}")
            names = _stage_contents(stage_fd, staging)
            if names and names != ["payload"]:
                raise ValueError(f"Unrecognized retention staging: {staging}")
            _check_exchange_directories(parent_fd, stage_fd, staging)
            entry = Path(f"/proc/self/fd/{parent_fd}") / evidence.link.name
            displaced = Path(f"/proc/self/fd/{stage_fd}") / "payload"
            if _entries(entry) != evidence.entries:
                raise ValueError(f"Recorded retention payload is not in place: {evidence.link}")
            if names and Identity.observe(displaced) != evidence.previous_link:
                raise ValueError(
                    f"Retention staging is not the displaced reference: {evidence.link}"
                )
            if names:
                displaced.unlink()
                os.fsync(stage_fd)
            _remove_empty_stage(parent_fd, stage_fd, staging)
            _check_retired_exchange(evidence, parent_fd)
        finally:
            os.close(stage_fd)


def _verify_retired_exchange(
    entry: Path,
    evidence: TransferPublication,
    parent_fd: int,
    verify: Callable[[Path], None],
) -> None:
    # An unrecorded exchange plus a vanished stage proves nothing about which bytes
    # reached the consumer, so this state stays for operator inspection.
    if not evidence.published:
        raise ValueError(f"Retention staging is missing: {evidence.staging}")
    _verify_recovered_payload(entry, evidence.entries, verify)
    os.fsync(parent_fd)
    _check_retired_exchange(evidence, parent_fd)


def _check_retired_exchange(evidence: TransferPublication, parent_fd: int) -> None:
    if not _same_canonical_directory(parent_fd, evidence.staging.parent):
        raise ValueError(f"Retention destination changed: {evidence.link.parent}")
    entry = Path(f"/proc/self/fd/{parent_fd}") / evidence.link.name
    if _entries(entry) != evidence.entries:
        raise ValueError(f"Recorded retention entries changed: {evidence.link}")
    try:
        os.stat(evidence.staging.name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError(f"Retention staging reappeared: {evidence.staging}")


def _retains_original_link(path: Path, transfer: Transfer) -> bool:
    if Identity.observe(path) != transfer.link_identity:
        return False
    return path.readlink() == transfer.original_target


def _same_canonical_directory(descriptor: int, path: Path) -> bool:
    return _same_directory(descriptor, path) and path.resolve(strict=True) == path


def _check_exchange_directories(parent_fd: int, stage_fd: int, staging: Path) -> None:
    if not (
        _same_canonical_directory(parent_fd, staging.parent) and _same_directory(stage_fd, staging)
    ):
        raise ValueError(f"Retention staging or destination changed: {staging}")


def _verify_recovered_payload(
    path: Path, entries: tuple[tuple[Path, Identity], ...], verify: Callable[[Path], None]
) -> None:
    if _entries(path) != entries:
        raise ValueError(f"Recorded retention payload does not match: {path}")
    verify(path)
    if _entries(path) != entries:
        raise ValueError(f"Retention payload changed during verification: {path}")


def _stage_contents(descriptor: int, staging: Path) -> list[str]:
    try:
        return os.listdir(descriptor)
    except OSError as error:
        raise OSError(error.errno, "Cannot inspect retention staging", str(staging)) from error


def _remove_empty_stage(parent_fd: int, stage_fd: int, staging: Path) -> None:
    _check_exchange_directories(parent_fd, stage_fd, staging)
    try:
        os.rmdir(staging.name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except OSError as error:
        raise OSError(error.errno, "Cannot retire retention staging", str(staging)) from error


def _publish(
    transfer: Transfer,
    staging: Path,
    parent_fd: int,
    stage_fd: int,
    verify: Callable[[Path], None],
    immutable: Callable[[Path, Path], bool],
    allow_copy: bool,
    record_publication: Callable[[TransferPublication], None] | None,
) -> None:
    pinned_stage = Path(f"/proc/self/fd/{stage_fd}")
    staged = pinned_stage / "payload"
    if _stage_contents(stage_fd, staging):
        raise ValueError(f"Retention staging contains unowned entries: {staging}")
    expected: tuple[tuple[Path, Identity], ...] = ()
    trusted = False
    try:
        _stage(transfer, staged, allow_copy=allow_copy, immutable=immutable)
        expected = _entries(staged)
        try:
            verify(staged)
        finally:
            _check_exchange_directories(parent_fd, stage_fd, staging)
            if _stage_contents(stage_fd, staging) != ["payload"] or _entries(staged) != expected:
                raise ValueError(f"Retention staging changed: {staging}")
            trusted = True
        os.fsync(stage_fd)
        os.fsync(parent_fd)
        identity = os.fstat(stage_fd)
        evidence = TransferPublication(
            transfer.link,
            transfer.link_identity,
            staging,
            (identity.st_dev, identity.st_ino),
            expected,
            published=False,
        )
        if record_publication is not None:
            trusted = False
            record_publication(evidence)
        _check_exchange_directories(parent_fd, stage_fd, staging)
        if _stage_contents(stage_fd, staging) != ["payload"] or _entries(staged) != expected:
            raise ValueError(f"Retention staging changed: {staging}")
        _validate_transfer(transfer)
        trusted = False
        _checked_exchange(transfer, parent_fd, stage_fd, expected)
        os.fsync(stage_fd)
        os.fsync(parent_fd)
        _check_published_exchange(transfer, evidence, parent_fd, stage_fd, ["payload"])
        if record_publication is not None:
            record_publication(replace(evidence, published=True))
            _check_published_exchange(transfer, evidence, parent_fd, stage_fd, ["payload"])
        _retire_published_exchange(transfer, evidence, parent_fd, stage_fd, ["payload"])
    finally:
        if trusted:
            _check_exchange_directories(parent_fd, stage_fd, staging)
            if _stage_contents(stage_fd, staging) == ["payload"] and _entries(staged) == expected:
                if staged.is_dir():
                    shutil.rmtree("payload", dir_fd=stage_fd)
                else:
                    staged.unlink()
                _remove_empty_stage(parent_fd, stage_fd, staging)
