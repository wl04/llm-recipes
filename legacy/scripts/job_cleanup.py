"""Freeze a reviewed group before applying its narrowly scoped cleanup actions."""

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from build_scratch import SCRATCH_CLEANUP, read_context_receipt
from build_scratch_cleanup import (
    ScratchCleanupReview,
    apply_scratch_cleanup,
    review_scratch_cleanup,
    scratch_cleanup_identity,
)
from candidate_admission import require_candidate_admission
from candidate_disposal import (
    discard_candidate,
    require_no_canonical_candidate_references,
    review_candidate_disposal,
)
from docker_bindings import inspect_overlapping_bindings, inspect_recorded_bindings
from docker_endpoint import DockerEngine
from job_archive import ArchivedJob
from job_history import (
    HistoryFiles,
    TerminalHistory,
    build_log_proof,
    preparation_proof,
    remove_preparation_files,
)
from lifecycle_locks import file_guard, trial_guard
from pinned_runtime_jobs import (
    HISTORY_CLEARED,
    JOB_DIRECTORY,
    history_cleared_marker,
    read_pinned_job,
)
from private_records import MAX_METADATA_BYTES, read_bounded_record, replace_private_record
from removal_entries import (
    EntryIdentity,
    RemovalEntry,
    RemovalState,
    has_safe_directory_permissions,
    pin_removal_entry,
    remove_entry,
)
from removal_mounts import require_unmounted_paths
from runtime_build_jobs import BuildScope, read_runtime_build
from runtime_selection import immutable_image

CleanupChoice = Literal["leftovers", "history", "candidate"]
JobKind = Literal["build", "preparation", "pinned-runtime", "candidate-tests"]
CleanupState = RemovalState | Literal["skipped", "deleting"]
MountCheck = Callable[[tuple[Path, Path], Path], None]
_JOURNAL = Path("operations/job-cleanup/approved.json")
_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


@dataclass(frozen=True)
class JobKey:
    kind: JobKind
    prefix: Path
    checkout: Path | None
    identifier: str

    @property
    def archive_key(self) -> ArchivedJob:
        return ArchivedJob(self.kind, self.checkout, self.identifier)


@dataclass(frozen=True)
class CleanupSelection:
    key: JobKey
    attempt: str | None = None


@dataclass(frozen=True)
class CleanupItem:
    selection: CleanupSelection
    detail: str
    bytes: int = 0
    proof: str | None = None
    candidate_image: str | None = None


@dataclass(frozen=True)
class CleanupReview:
    prefix: Path
    choice: CleanupChoice
    items: tuple[CleanupItem, ...]

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in self.items)

    @property
    def unknown_docker_bytes(self) -> bool:
        return self.choice == "candidate" and any(
            item.selection.key.kind in {"build", "candidate-tests"} for item in self.items
        )

    @property
    def approvable(self) -> bool:
        return any(item.proof is not None for item in self.items)


@dataclass(frozen=True)
class CleanupTarget:
    selection: CleanupSelection
    proof: str
    state: CleanupState = "pending"
    history_entry: RemovalEntry | None = None
    candidate_image: str | None = None
    files: HistoryFiles = ()


@dataclass(frozen=True)
class ApprovedCleanup:
    identifier: str
    prefix: Path
    choice: CleanupChoice
    targets: tuple[CleanupTarget, ...]


def require_snapshot_image_admission(prefix: Path, application: Path) -> None:
    """Fence snapshot activation under the installation guard while a DELETE may still run."""
    group = pending_job_cleanup(prefix)
    if group is None or group.choice != "candidate":
        return
    deleting = tuple(
        target.candidate_image
        for target in group.targets
        if target.state == "deleting" and target.candidate_image is not None
    )
    if deleting:
        try:
            require_no_canonical_candidate_references(application, prefix, deleting)
        except _ERRORS as error:
            raise ValueError(
                f"Cannot activate the snapshot; reconcile candidate cleanup: {error}"
            ) from error


def _check_prefix(prefix: Path) -> None:
    if not prefix.is_absolute() or prefix != prefix.resolve():
        raise ValueError("Job cleanup requires a canonical installation prefix")


def _check_scope(prefix: Path, selection: CleanupSelection) -> None:
    key = selection.key
    if key.prefix != prefix:
        raise ValueError("Job cleanup is outside the reviewed installation")
    if not re.fullmatch(r"[0-9a-f]{32}", key.identifier):
        raise ValueError("Invalid cleanup job ID")
    if key.kind in {"build", "candidate-tests"}:
        checkout = key.checkout
        if checkout is None or not checkout.is_absolute() or checkout.resolve() != checkout:
            raise ValueError("Invalid cleanup checkout")
        if selection.attempt is not None and not re.fullmatch(r"[0-9a-f]{32}", selection.attempt):
            raise ValueError("Invalid cleanup attempt ID")
    elif key.checkout is not None or selection.attempt is not None:
        raise ValueError("Prefix-scoped cleanup cannot specify a checkout or attempt")


def _scratch(selection: CleanupSelection, *, include_completed: bool) -> ScratchCleanupReview:
    key = selection.key
    if key.checkout is None or selection.attempt is None:
        raise ValueError("No finished build attempt was selected")
    review = review_scratch_cleanup(
        BuildScope(key.checkout, key.prefix), key.identifier, include_completed=include_completed
    )
    if review.job.attempt != selection.attempt:
        raise ValueError("The selected build attempt changed")
    return review


def _replay_scratch(
    target: CleanupTarget, check_mounts: MountCheck | None
) -> Literal["completed", "skipped"]:
    selection = target.selection
    key = selection.key
    assert key.checkout is not None
    assert selection.attempt is not None
    scope = BuildScope(key.checkout, key.prefix)
    read_runtime_build(scope, key.identifier)
    with file_guard(scope.job_directory(key.identifier) / ".writer.lock", exclusive=False):
        _, current = read_runtime_build(scope, key.identifier)
        retired = selection.attempt if current.attempt != selection.attempt else None
        scratch = review_scratch_cleanup(
            scope, key.identifier, include_completed=True, retired_attempt=retired
        )
        if scratch_cleanup_identity(scratch) != target.proof:
            raise ValueError("The approved build context changed")
        if scratch.entry.state == "completed":
            return "completed"
        if retired is not None:
            if scratch.resuming:
                raise ValueError("A retired attempt still has an unfinished scratch receipt")
            return "skipped"
    if check_mounts is None:
        apply_scratch_cleanup(scratch)
    else:
        apply_scratch_cleanup(scratch, check_mounts=check_mounts)
    return "completed"


def _pinned_directory(key: JobKey) -> Path:
    directory = key.prefix / JOB_DIRECTORY / key.identifier
    if directory.resolve(strict=True) != directory or not has_safe_directory_permissions(
        directory.lstat()
    ):
        raise ValueError("Unexpected pinned job history directory")
    return directory


def _check_history_files(directory: Path, entry: RemovalEntry | None = None) -> None:
    allowed = {".writer.lock", "record.json"}
    if entry is not None:
        allowed.update((HISTORY_CLEARED, entry.quarantine.name))
    try:
        entries = set(os.listdir(directory))
    except FileNotFoundError as error:
        raise ValueError("Pinned job directory disappeared during cleanup") from error
    if entries - allowed:
        raise ValueError("Pinned job has staging, waiter evidence, logs, or unexpected files")
    if (directory / HISTORY_CLEARED).exists() and (
        not history_cleared_marker(read_bounded_record(directory / HISTORY_CLEARED))
    ):
        raise ValueError("Pinned job history retirement receipt changed")


def _record_snapshot(path: Path) -> tuple[str, os.stat_result, bytes]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError("Pinned record is not a private, singly linked file")
    content = read_bounded_record(path, max_bytes=16_384)
    after = path.lstat()
    if not os.path.samestat(info, after) or info.st_ctime_ns != after.st_ctime_ns:
        raise ValueError("Pinned record changed while it was read")
    identity = (info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size)
    return hashlib.sha256(repr(identity).encode() + content).hexdigest(), info, content


def _history_proof(parent: EntryIdentity, record: str) -> str:
    identity = (parent.device, parent.inode, parent.kind, record)
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def _review_pinned_history(key: JobKey) -> tuple[str, os.stat_result, EntryIdentity]:
    directory = _pinned_directory(key)
    parent = EntryIdentity.observe(directory.lstat())
    _check_history_files(directory)
    path = directory / "record.json"
    proof, info, _ = _record_snapshot(path)
    job = read_pinned_job(key.prefix, key.identifier)
    if job.state not in {"reused", "failed", "cancelled"} or job.build_worker is not None:
        raise ValueError("Pinned job has active work or evidence that must be retained")
    if _record_snapshot(path)[0] != proof or EntryIdentity.observe(directory.lstat()) != parent:
        raise ValueError("Pinned record or its directory changed during review")
    return _history_proof(parent, proof), info, parent


def _terminal_history(selection: CleanupSelection) -> TerminalHistory:
    key = selection.key
    build = BuildScope(key.checkout, key.prefix) if key.checkout is not None else None
    return TerminalHistory(key.prefix, key.identifier, build, selection.attempt)


def _review_item(selection: CleanupSelection, choice: CleanupChoice) -> CleanupItem:
    key = selection.key
    try:
        if choice == "leftovers" and key.kind == "build":
            scratch = _scratch(selection, include_completed=False)
            root = scratch.entry.quarantine if scratch.resuming else scratch.entry.path
            if scratch.resuming and scratch.entry.path.is_dir():
                root = scratch.entry.path
            remaining_bytes = sum(
                entry.size for entry in scratch.context if (root / entry.relative).exists()
            )
            return CleanupItem(
                selection,
                f"Remove {scratch.entry.path}; retain build record, logs and image",
                remaining_bytes,
                scratch_cleanup_identity(scratch),
            )
        if choice == "leftovers":
            return CleanupItem(selection, "No receipted build context for this job")
        if choice == "history" and key.kind == "pinned-runtime":
            proof, info, _ = _review_pinned_history(key)
            path = key.prefix / JOB_DIRECTORY / key.identifier / "record.json"
            return CleanupItem(
                selection,
                f"Remove {path}; keep the image",
                info.st_size,
                proof,
            )
        if choice == "history" and key.kind in {"preparation", "build"}:
            history = _terminal_history(selection)
            proof, size, _ = history.review()
            detail = (
                f"Remove {history.path}; keep build, trial and rollback evidence"
                if key.kind == "build"
                else f"Remove completed record, logs and exit receipts in {history.path}"
            )
            return CleanupItem(selection, detail, size, proof)
        if choice == "history":
            return CleanupItem(
                selection,
                "Retain trial, rollback, or retry evidence; archive finished rows instead",
            )
        if key.kind == "build":
            if key.checkout is None or selection.attempt is None:
                raise ValueError("No successful candidate attempt was selected")
            candidate = review_candidate_disposal(
                BuildScope(key.checkout, key.prefix), key.identifier, selection.attempt
            )
            return CleanupItem(
                selection,
                f"Remove {candidate.image} on Docker daemon {candidate.daemon} "
                f"({candidate.engine.endpoint}); retain approval, receipt, history, logs and "
                "model outputs. The image will no longer be available for testing or attachment."
                + "".join(f"\nRemove generated trial: {path}" for path in candidate.trial_paths),
                candidate.trial_bytes,
                proof=candidate.proof,
                candidate_image=candidate.image,
            )
        if key.kind == "candidate-tests":
            return CleanupItem(
                selection, "Keep candidate-test history and outputs; no exclusive ownership proved"
            )
        return CleanupItem(selection, "This job does not own an attachable candidate")
    except _ERRORS as error:
        return CleanupItem(selection, str(error))


def review_job_cleanup(
    prefix: Path, selections: tuple[CleanupSelection, ...], choice: CleanupChoice
) -> CleanupReview:
    """Read the checked jobs without updating archive, job, or artifact state."""
    _check_prefix(prefix)
    unique = tuple(dict.fromkeys(selections))
    for selection in unique:
        _check_scope(prefix, selection)
    return CleanupReview(prefix, choice, tuple(_review_item(item, choice) for item in unique))


def _journal_content(group: ApprovedCleanup) -> bytes:
    targets = []
    for item in group.targets:
        key = item.selection.key
        entry = item.history_entry
        targets.append(
            {
                "kind": key.kind,
                "checkout": str(key.checkout) if key.checkout is not None else None,
                "job": key.identifier,
                "attempt": item.selection.attempt,
                "proof": item.proof,
                "state": item.state,
                "identities": [asdict(entry.parent), asdict(entry.target)]
                if entry is not None
                else None,
                **({"image": item.candidate_image} if group.choice == "candidate" else {}),
                **({"files": item.files} if item.files else {}),
            }
        )
    return json.dumps(
        {
            "schema": 1,
            "id": group.identifier,
            "prefix": str(group.prefix),
            "choice": group.choice,
            "targets": targets,
        },
        sort_keys=True,
    ).encode()


def _history_entry(
    selection: CleanupSelection,
    operation: str,
    index: int,
    parent: EntryIdentity,
    target: EntryIdentity,
) -> RemovalEntry:
    key = selection.key
    path = (
        key.prefix / JOB_DIRECTORY / key.identifier / "record.json"
        if key.kind == "pinned-runtime"
        else _terminal_history(selection).path
    )
    return RemovalEntry(
        path,
        path.with_name(f".lifecycle-remove-{operation}-{index}"),
        parent,
        target,
    )


def _read_identity(value: object) -> EntryIdentity:
    if (
        not isinstance(value, dict)
        or set(value) != {"device", "inode", "kind"}
        or any(type(item) is not int for item in value.values())
    ):
        raise ValueError("Invalid history removal identity")
    return EntryIdentity(value["device"], value["inode"], value["kind"])


def pending_job_cleanup(prefix: Path) -> ApprovedCleanup | None:
    """Read only the durable approved group; missing means there is nothing to resume."""
    _check_prefix(prefix)
    try:
        data = read_bounded_record(prefix / _JOURNAL)
    except FileNotFoundError:
        return None
    try:
        value = json.loads(data)
        if (
            type(value["schema"]) is not int
            or value["schema"] != 1
            or value["prefix"] != str(prefix)
            or value["choice"] not in ("history", "leftovers", "candidate")
            or not re.fullmatch(r"[0-9a-f]{32}", value["id"])
            or not isinstance(value["targets"], list)
            or not value["targets"]
        ):
            raise ValueError("Invalid approved group")
        choice = value["choice"]
        group_id = value["id"]
        targets: list[CleanupTarget] = []
        seen = set()
        for index, item in enumerate(value["targets"]):
            checkout_value = item["checkout"]
            checkout = Path(checkout_value) if checkout_value is not None else None
            key = JobKey(item["kind"], prefix, checkout, item["job"])
            selection = CleanupSelection(key, item["attempt"])
            _check_scope(prefix, selection)
            proof, state = item["proof"], item["state"]
            if key in seen or not re.fullmatch(r"[0-9a-f]{64}", proof):
                raise ValueError("Invalid cleanup target identity")
            seen.add(key)
            candidate_image = None
            files: HistoryFiles = ()
            if (
                choice == "history"
                and key.kind in {"pinned-runtime", "build", "preparation"}
                and state in {"pending", "detached", "completed", "skipped"}
            ):
                parent, target = map(_read_identity, item["identities"])
                if key.kind == "preparation":
                    files = tuple((name, digest) for name, digest in item["files"])
                    if (
                        target.kind != stat.S_IFDIR
                        or not files
                        or preparation_proof(files) != proof
                        or "record.json" not in dict(files)
                        or any(
                            not re.fullmatch(r"record\.json|[\w.-]+\.(exit|log|log\.json)", name)
                            or not re.fullmatch(r"[0-9a-f]{64}", digest)
                            for name, digest in files
                        )
                    ):
                        raise ValueError("Invalid preparation history target")
                elif target.kind != stat.S_IFREG:
                    raise ValueError("Invalid history target kind")
                entry = _history_entry(selection, group_id, index, parent, target)
            elif (
                choice == "leftovers"
                and key.kind == "build"
                and selection.attempt is not None
                and item["identities"] is None
                and state in {"pending", "completed", "skipped"}
            ):
                entry = None
            elif (
                choice == "candidate"
                and key.kind == "build"
                and selection.attempt is not None
                and item["identities"] is None
                and state in {"pending", "deleting", "completed", "skipped"}
            ):
                entry = None
                candidate_image = immutable_image(item["image"])
            else:
                raise ValueError("Invalid cleanup target scope")
            targets.append(CleanupTarget(selection, proof, state, entry, candidate_image, files))
        group = ApprovedCleanup(group_id, prefix, choice, tuple(targets))
        if json.loads(_journal_content(group)) != value:
            raise ValueError("Invalid cleanup group fields")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Unreadable approved job cleanup group; no cleanup performed") from error
    return group


def _write_group(group: ApprovedCleanup) -> None:
    path = group.prefix / _JOURNAL
    content = _journal_content(group)
    if len(content) > MAX_METADATA_BYTES:
        raise ValueError("Approved cleanup group is too large")
    with _open_directory(path.parent) as descriptor:
        replace_private_record(descriptor, path.name, content)


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    if path.resolve(strict=True) != path or not has_safe_directory_permissions(path.lstat()):
        raise ValueError(f"Unexpected job cleanup directory: {path}")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if EntryIdentity.observe(path.lstat()) != EntryIdentity.observe(os.fstat(descriptor)):
            raise ValueError(f"Job cleanup directory changed: {path}")
        yield descriptor
    finally:
        os.close(descriptor)


def _pin_target(
    item: CleanupItem, choice: CleanupChoice, operation: str, index: int
) -> CleanupTarget:
    assert item.proof is not None
    key = item.selection.key
    entry: RemovalEntry | None
    if choice == "history" and key.kind in {"build", "preparation"}:
        history = _terminal_history(item.selection)
        proof, _, files = history.review()
        if proof != item.proof:
            raise ValueError("History changed; review the group again")
        info = history.path.lstat()
        entry = pin_removal_entry(
            history.path, (info.st_dev, info.st_ino), operation=operation, index=index
        )
        return CleanupTarget(item.selection, proof, history_entry=entry, files=files)
    if choice == "history":
        proof, info, parent = _review_pinned_history(key)
        if proof != item.proof:
            raise ValueError("Pinned record changed; review the group again")
        path = key.prefix / JOB_DIRECTORY / key.identifier / "record.json"
        entry = pin_removal_entry(
            path, (info.st_dev, info.st_ino), operation=operation, index=index
        )
        if entry.parent != parent:
            raise ValueError("Pinned record directory changed; review the group again")
    else:
        entry = None
    return CleanupTarget(
        item.selection, item.proof, history_entry=entry, candidate_image=item.candidate_image
    )


def _check_history_mounts(
    paths: tuple[Path, Path], prefix: Path, endpoint: str, daemon: str
) -> None:
    require_unmounted_paths(paths)
    recorded = DockerEngine.from_endpoint(endpoint, interactive=False)
    current = DockerEngine.current(interactive=False)
    scope = (paths[0].parent,)
    if inspect_overlapping_bindings(
        scope, engine=recorded, expected_daemon=daemon
    ) or inspect_recorded_bindings(scope, prefix=prefix, current=current):
        raise ValueError("A container still mounts pinned job history")
    require_unmounted_paths(paths)


def _sync_history_marker(directory: int) -> None:
    # An empty marker needs no temporary file or content write to recover.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(
            HISTORY_CLEARED, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
        )
    except FileExistsError:
        descriptor = os.open(HISTORY_CLEARED, flags, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not history_cleared_marker(os.read(descriptor, 64))
        ):
            raise ValueError("Pinned job history retirement receipt changed")
        os.fsync(descriptor)
        os.fsync(directory)
    finally:
        os.close(descriptor)


def _remove_terminal_history(
    target: CleanupTarget, save: Callable[[RemovalState], None], check_mounts: MountCheck | None
) -> None:
    history = _terminal_history(target.selection)
    approved = target.history_entry
    assert approved is not None
    if target.state not in {"pending", "detached"}:
        raise ValueError("Invalid terminal history cleanup state")
    paths = approved.path, approved.quarantine
    with (
        trial_guard(history.prefix, exclusive=True),
        file_guard(history.writer, exclusive=True),
        file_guard(history.prefix / ".install.lock", exclusive=True),
    ):
        if check_mounts is not None:
            check_mounts(paths, history.prefix)
        else:
            require_unmounted_paths(paths)
            current = DockerEngine.current(interactive=False)
            if inspect_recorded_bindings(
                (approved.path.parent,), prefix=history.prefix, current=current
            ):
                raise ValueError("A container mounts job history")
            require_unmounted_paths(paths)
        if approved.path.exists():
            proof, _, files = history.review(locked=True)
            if proof != target.proof or files != target.files:
                raise ValueError("Job history changed; keep the reviewed files")

        def check(path: Path, identity: EntryIdentity) -> None:
            if path != approved.quarantine or identity != approved.target:
                raise ValueError("Unexpected job history entry")
            if history.build is None:
                remove_preparation_files(path, identity, target.files)
            elif build_log_proof(path) != target.proof:
                raise ValueError("Build log changed; keep the reviewed files")

        remove_entry(
            replace(approved, state=target.state),
            record=lambda entry: save(entry.state),
            check_child=check,
        )


def _remove_history(
    target: CleanupTarget, save: Callable[[RemovalState], None], check_mounts: MountCheck | None
) -> None:
    key = target.selection.key
    approved = target.history_entry
    assert approved is not None
    if target.state == "skipped":
        raise ValueError("Cannot remove skipped job history")
    if key.kind != "pinned-runtime":
        _remove_terminal_history(target, save, check_mounts)
        return
    directory = _pinned_directory(key)
    # The job writer inode remains in place after cleanup; a waiter cannot bypass the lease.
    with (
        trial_guard(key.prefix, exclusive=True),
        file_guard(directory / ".writer.lock", exclusive=True),
        file_guard(key.prefix / ".install.lock", exclusive=True),
    ):
        if EntryIdentity.observe(directory.lstat()) != approved.parent:
            raise ValueError("Pinned history parent changed")
        _check_history_files(directory, approved)
        if approved.path.exists():
            job = read_pinned_job(key.prefix, key.identifier)
            if job.state not in {"reused", "failed", "cancelled"} or job.build_worker is not None:
                raise ValueError("Pinned job is not finished independently of Docker workers")
            if check_mounts is None:
                _check_history_mounts(
                    (approved.path, approved.quarantine), key.prefix, job.endpoint, job.daemon
                )
        elif approved.quarantine.exists() and check_mounts is None:
            proof, _, content = _record_snapshot(approved.quarantine)
            if _history_proof(approved.parent, proof) != target.proof:
                raise ValueError("Pinned history quarantine changed")
            try:
                data = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("Pinned history quarantine is unreadable") from error
            endpoint = data.get("endpoint") if isinstance(data, dict) else None
            daemon = data.get("daemon") if isinstance(data, dict) else None
            if not isinstance(endpoint, str) or not isinstance(daemon, str):
                raise ValueError("Pinned history quarantine is missing Docker identity")
            _check_history_mounts(
                (approved.path, approved.quarantine), key.prefix, endpoint, daemon
            )
        if check_mounts is not None:
            check_mounts((approved.path, approved.quarantine), key.prefix)
        _check_history_files(directory, approved)
        for path in (approved.path, approved.quarantine):
            if (
                path.exists()
                and _history_proof(approved.parent, _record_snapshot(path)[0]) != target.proof
            ):
                raise ValueError("Pinned record changed; keep its history")
        with _open_directory(directory) as descriptor:
            if EntryIdentity.observe(os.fstat(descriptor)) != approved.parent:
                raise ValueError("Pinned history parent changed")
            _sync_history_marker(descriptor)

        def check_file(path: Path, identity: EntryIdentity) -> None:
            if (
                identity != approved.target
                or _history_proof(approved.parent, _record_snapshot(path)[0]) != target.proof
            ):
                raise ValueError("Pinned history quarantine changed")

        if target.state not in {"pending", "detached", "completed"}:
            raise ValueError("Invalid pinned history cleanup state")
        remove_entry(
            replace(approved, state=target.state),
            record=lambda entry: save(entry.state),
            check_child=check_file,
        )


def _sync_group(group: ApprovedCleanup) -> None:
    # Sync the journal's directory and ancestors before replay, including after interrupted setup.
    path = group.prefix / _JOURNAL
    for directory in (path.parent, path.parent.parent, group.prefix):
        with _open_directory(directory) as descriptor:
            os.fsync(descriptor)


def _retire_group(group: ApprovedCleanup) -> None:
    path = group.prefix / _JOURNAL
    with _open_directory(path.parent) as descriptor:
        try:
            os.unlink(path.name, dir_fd=descriptor)
        except FileNotFoundError as error:
            raise ValueError("Approved cleanup disappeared before retirement") from error
        os.fsync(descriptor)


def _run_group(group: ApprovedCleanup, check_mounts: MountCheck | None) -> tuple[str, ...]:
    _sync_group(group)
    reasons = []
    for index, target in enumerate(group.targets):
        if target.state in {"completed", "skipped"}:
            continue

        def save(
            state: CleanupState, *, index: int = index, target: CleanupTarget = target
        ) -> None:
            nonlocal group
            targets = list(group.targets)
            targets[index] = replace(target, state=state)
            updated = replace(group, targets=tuple(targets))
            _write_group(updated)
            group = updated

        try:
            if target.history_entry is not None:
                _remove_history(target, save, check_mounts)
            elif target.candidate_image is not None:
                key = target.selection.key
                attempt = target.selection.attempt
                assert key.checkout is not None
                assert attempt is not None
                discard_candidate(
                    BuildScope(key.checkout, key.prefix),
                    key.identifier,
                    attempt,
                    target.candidate_image,
                    target.proof,
                    deleting=target.state == "deleting",
                    record_deleting=lambda: save("deleting"),
                )
                save("completed")
            else:
                save(_replay_scratch(target, check_mounts))
        except _ERRORS as error:
            reasons.append(f"{target.selection.key.identifier}: {error}")
    if not reasons:
        _retire_group(group)
    return tuple(reasons)


def _require_untouched(target: CleanupTarget) -> None:
    # A crash can leave group progress behind a target's own durable intent.
    selection = target.selection
    key = selection.key
    if target.history_entry is not None:
        entry = target.history_entry
        directory = entry.path.parent
        try:
            names = os.listdir(directory)
        except OSError as error:
            raise ValueError(f"Cannot confirm untouched pinned history: {directory}") from error
        if HISTORY_CLEARED in names or entry.quarantine.name in names:
            raise ValueError("History cleanup has started; resume instead")
        if (
            EntryIdentity.observe(directory.lstat()) != entry.parent
            or EntryIdentity.observe(entry.path.lstat()) != entry.target
        ):
            raise ValueError("Pinned history identity changed")
        return
    assert key.checkout is not None
    assert selection.attempt is not None
    scope = BuildScope(key.checkout, key.prefix)
    _, job = read_runtime_build(scope, key.identifier)
    if target.candidate_image is not None:
        if job.attempt != selection.attempt or job.image_id != target.candidate_image:
            raise ValueError("The approved candidate changed")
        require_candidate_admission(scope, job)
        return

    # A changed file blocks deletion, but not keeping the same undetached context.
    approved = replace(job, attempt=selection.attempt)
    attempt = approved.attempt_directory(scope)
    if attempt.resolve(strict=True) != attempt:
        raise ValueError("Redirected build attempt")
    try:
        names = os.listdir(attempt)
    except OSError as error:
        raise ValueError(f"Cannot confirm untouched build attempt: {attempt}") from error
    if SCRATCH_CLEANUP in names:
        raise ValueError("Build scratch cleanup has started; resume instead")
    context = read_context_receipt(attempt)
    root = next((item for item in context if item.relative == "."), None)
    if root is None:
        raise ValueError("Cannot confirm the build context root")
    entry = pin_removal_entry(
        attempt / "container", (root.device, root.inode), operation=selection.attempt, index=0
    )
    scratch = ScratchCleanupReview(scope, approved, context, entry, resuming=False)
    if entry.target.kind != stat.S_IFDIR or scratch_cleanup_identity(scratch) != target.proof:
        raise ValueError("The approved build context changed")


def skip_pending_job_cleanup(expected: ApprovedCleanup) -> tuple[CleanupSelection, ...]:
    """Keep all untouched pending targets in the displayed group without replaying any deletion."""
    prefix = expected.prefix
    _check_prefix(prefix)
    with (
        file_guard((prefix / _JOURNAL).with_name(".cleanup.lock"), exclusive=True),
        trial_guard(prefix, exclusive=True),
    ):
        group = pending_job_cleanup(prefix)
        if group is None or group != expected:
            raise ValueError("Approved job cleanup group changed; reopen Cleanup")
        _sync_group(group)
        pending = tuple(target for target in group.targets if target.state == "pending")
        if not pending:
            raise ValueError("No pending targets to skip; resume cleanup instead")
        for target in pending:
            _require_untouched(target)
        targets = tuple(
            replace(target, state="skipped") if target.state == "pending" else target
            for target in group.targets
        )
        updated = replace(group, targets=targets)
        _write_group(updated)
        if all(target.state in {"completed", "skipped"} for target in targets):
            _retire_group(updated)
        return tuple(target.selection for target in pending)


def apply_job_cleanup(
    review: CleanupReview,
    *,
    check_mounts: MountCheck | None = None,
    confirm_exclusive: bool = False,
) -> tuple[str, ...]:
    """Persist the reviewed actions before executing; return blockers for pending items."""
    if not review.approvable:
        raise ValueError("No reviewed job artifacts are eligible for cleanup")
    if review.choice == "candidate" and not confirm_exclusive:
        raise ValueError("Confirm exclusive management and no outside references to the candidate")
    _check_prefix(review.prefix)
    path = review.prefix / _JOURNAL
    with file_guard(path.with_name(".cleanup.lock"), exclusive=True):
        if pending_job_cleanup(review.prefix) is not None:
            raise ValueError("Resume the approved job cleanup group first")
        if (
            review_job_cleanup(
                review.prefix, tuple(item.selection for item in review.items), review.choice
            )
            != review
        ):
            raise ValueError("Job cleanup review changed; review the group again")
        operation = uuid4().hex
        eligible = [item for item in review.items if item.proof is not None]
        targets = tuple(
            _pin_target(item, review.choice, operation, index)
            for index, item in enumerate(eligible)
        )
        group = ApprovedCleanup(operation, review.prefix, review.choice, targets)
        _write_group(group)
        return _run_group(group, check_mounts)


def resume_job_cleanup(
    prefix: Path,
    *,
    expected_group: str | None = None,
    check_mounts: MountCheck | None = None,
    confirm_exclusive: bool = False,
) -> tuple[str, ...]:
    """Continue the saved group without adding jobs or selecting newer attempts."""
    _check_prefix(prefix)
    with file_guard((prefix / _JOURNAL).with_name(".cleanup.lock"), exclusive=True):
        group = pending_job_cleanup(prefix)
        if group is None:
            raise ValueError("No approved job cleanup group to resume")
        if expected_group is not None and group.identifier != expected_group:
            raise ValueError("Approved job cleanup group changed; reopen Cleanup")
        if group.choice == "candidate" and not confirm_exclusive:
            raise ValueError(
                "Confirm exclusive management and no outside references to the candidate"
            )
        return _run_group(group, check_mounts)
