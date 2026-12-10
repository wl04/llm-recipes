"""Apply a confirmed removal under coordinated guards with recoverable journal evidence."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from docker_endpoint import DockerEngine
from local_artifacts import recipe_output_records, require_no_shared_source_scope
from removal_entries import RemovalEntry, pin_removal_entry
from removal_journal import (
    DeletionJournal,
    RemovalRecovery,
    create_deletion_journal,
    finish_deletion_retirement,
    open_deletion_journal,
    removal_journal_state,
)
from removal_mounts import require_safe_removal_mounts
from removal_safety import RemovalPlan, guard_removal_scope, plan_removal, tolerate_in_flight
from retained_artifacts import (
    Identity,
    Transfer,
    TransferPublication,
    materialize,
    resume_materialization,
    retire_recorded_exchange,
)
from retained_verification import RetainedTransferProof, bind_retained_transfers

_EVIDENCE_KEYS = frozenset(
    {
        "schema",
        "link",
        "previous_link",
        "staging",
        "staging_identity",
        "entries",
        "published",
    }
)
_IDENTITY_KEYS = frozenset({"device", "inode", "mode", "mtime_ns", "size"})


@dataclass(frozen=True)
class RemovalResult:
    """What one confirmed removal execution applied."""

    operation: str
    deleted: tuple[Path, ...]
    preserved: tuple[Path, ...]


def execute_removal(
    plan: RemovalPlan,
    *,
    checkout: Path,
    trial_registries: tuple[Path, ...],
    confirm: bool,
    confirm_user_data: bool = False,
    allow_copy: bool = False,
    immutable: Callable[[Path, Path], bool] | None = None,
    engine: DockerEngine | None = None,
    started: Callable[[str], None] | None = None,
) -> RemovalResult:
    """Preserve retained consumers, then delete exactly the previewed recipe scope.

    Only ``confirm`` authorizes deletion, and ``confirm_user_data`` additionally authorizes
    deleting recipe-owned user data. A failure leaves published evidence that
    ``recover_removal`` consumes; nothing here infers scope from the filesystem alone.
    """
    if not confirm:
        raise ValueError(f"Removal of {plan.inventory.recipe} requires explicit confirmation")
    _require_user_data_approval(plan, confirm_user_data)
    operation = uuid.uuid4().hex
    prefix, models = plan.inventory.prefix, plan.inventory.models
    targets = _targets(plan)
    if not targets:
        raise ValueError(f"Nothing to remove for {plan.inventory.recipe}")
    with guard_removal_scope(plan, engine=engine):
        proofs = _authority(plan, checkout, trial_registries)
        entries = tuple(
            pin_removal_entry(path, identity, operation=operation, index=index)
            for index, (path, identity) in enumerate(targets)
        )
        with (
            create_deletion_journal(
                prefix,
                operation,
                models,
                plan.inventory.recipe,
                entries,
                categories=plan.categories,
            ) as journal,
            _recoverable(operation),
        ):
            if started is not None:
                started(operation)
            _publish(plan, proofs, journal, operation, allow_copy=allow_copy, immutable=immutable)
            journal.remove_entries(check=_mount_checker(prefix, models))
            journal.retire(verify=_final_check(plan, proofs))
    return RemovalResult(
        operation, tuple(path for path, _ in targets), tuple(item.link for item in plan.transfers)
    )


def recover_removal(
    prefix: Path,
    models: Path,
    operation: str,
    *,
    checkout: Path,
    trial_registries: tuple[Path, ...],
    allow_copy: bool = False,
    immutable: Callable[[Path, Path], bool] | None = None,
    engine: DockerEngine | None = None,
) -> RemovalResult:
    """Finish one journaled removal from its saved entries and transfer evidence."""
    state = removal_journal_state(prefix, operation)
    if state == "retiring":
        finish_deletion_retirement(prefix, operation)
        return RemovalResult(operation, (), ())
    if state == "complete":
        return RemovalResult(operation, (), ())
    recovery = RemovalRecovery.read(prefix, operation)
    plan = tolerate_in_flight(
        plan_removal(prefix, models, recovery.recipe, categories=recovery.categories),
        recovery,
    )
    if plan.inventory.models != recovery.models:
        raise ValueError(
            f"Removal operation {operation} was created for {recovery.models}, "
            f"not {plan.inventory.models}"
        )
    with _recoverable(operation), guard_removal_scope(plan, engine=engine, recovery=recovery):
        proofs = _authority(plan, checkout, trial_registries)
        with open_deletion_journal(prefix, operation) as journal:
            saved = journal.entries
            _require_coverage(plan, saved, prefix)
            _publish(plan, proofs, journal, operation, allow_copy=allow_copy, immutable=immutable)
            journal.remove_entries(check=_mount_checker(prefix, models))
            journal.retire(verify=_final_check(plan, proofs))
    return RemovalResult(
        operation,
        tuple(entry.path for entry in saved if entry.state != "completed"),
        tuple(item.link for item in plan.transfers),
    )


@contextmanager
def _recoverable(operation: str) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as error:
        raise ValueError(f"Removal operation {operation} requires recovery: {error}") from error


def _require_user_data_approval(plan: RemovalPlan, confirm_user_data: bool) -> None:
    if not plan.inventory.user_data or confirm_user_data:
        return
    listed = ", ".join(str(path) for path in plan.inventory.user_data)
    raise ValueError(
        "Removal deletes recipe-owned user data; confirm user data explicitly: " + listed
    )


def _authority(
    plan: RemovalPlan, checkout: Path, trial_registries: tuple[Path, ...]
) -> dict[Path, RetainedTransferProof]:
    proofs = bind_retained_transfers(plan, checkout, trial_registries=trial_registries)
    authority = {proof.transfer.link: proof for proof in proofs}
    if len(authority) != len(plan.transfers):
        raise ValueError("Retained transfer authority is ambiguous")
    return authority


def _targets(plan: RemovalPlan) -> tuple[tuple[Path, tuple[int, int]], ...]:
    """Order approved paths so recorded children are removed with their parent."""
    selected: list[tuple[Path, tuple[int, int]]] = []
    records: dict[Path, tuple[int, int]] = {}
    for artifact in sorted(
        plan.inventory.artifacts, key=lambda item: (len(item.path.parts), str(item.path))
    ):
        record, pinned = artifact.ownership, artifact.ownership_identity
        if record is not None and pinned is not None:
            records[record] = (pinned[0], pinned[1])
        if any(path == artifact.path or artifact.path.is_relative_to(path) for path, _ in selected):
            continue
        selected.append((artifact.path, (artifact.device, artifact.inode)))
    return tuple(selected) + tuple(sorted(records.items()))


def _check_mounts(prefix: Path, models: Path, scopes: tuple[Path, ...]) -> None:
    require_safe_removal_mounts(prefix, models, scopes)


def _mount_checker(prefix: Path, models: Path) -> Callable[[RemovalEntry], None]:
    def check(entry: RemovalEntry) -> None:
        _check_mounts(prefix, models, (entry.path, entry.quarantine))
        require_no_shared_source_scope(prefix, models, entry.path, entry.quarantine)

    return check


def _require_coverage(plan: RemovalPlan, saved: tuple[RemovalEntry, ...], prefix: Path) -> None:
    """Require the journal to cover today's plan, with only own records and committed work extra.

    Pending entries must match the plan or one of this recipe's ownership records. Detached or
    completed entries are this operation's own durable evidence, so their paths may no longer be
    planned while the quarantined payload still awaits final verification.
    """
    planned = {path for path, _ in _targets(plan)}
    recorded = {entry.path for entry in saved}
    missing = sorted(str(path) for path in planned - recorded)
    if missing:
        raise ValueError(
            "Removal scope changed since the journal; review a new plan: " + ", ".join(missing)
        )
    models = plan.inventory.models
    allowed = planned | recipe_output_records(prefix, models, plan.inventory.recipe)
    extra = sorted(
        str(entry.path) for entry in saved if entry.state == "pending" and entry.path not in allowed
    )
    if extra:
        raise ValueError("Deletion journal covers an unplanned path: " + ", ".join(extra))


def _publish(
    plan: RemovalPlan,
    proofs: dict[Path, RetainedTransferProof],
    journal: DeletionJournal,
    operation: str,
    *,
    allow_copy: bool,
    immutable: Callable[[Path, Path], bool] | None,
) -> None:
    share = immutable or (lambda _source, _consumer: False)
    planned = {_token(transfer.link) for transfer in plan.transfers}
    for retired in journal.evidence_tokens():
        content = journal.read_evidence(retired)
        if content is None:
            continue
        if retired in planned:
            continue
        evidence = _decode_evidence(content)
        if _token(evidence.link) != retired or evidence.staging.parent != evidence.link.parent:
            raise ValueError(f"Retention recovery evidence does not match its identity: {retired}")
        if _scope_remains(evidence.staging.parent):
            retire_recorded_exchange(evidence)
        journal.remove_evidence(retired)

    for transfer in plan.transfers:
        proof = proofs.get(transfer.link)
        if proof is None:
            raise ValueError(f"Cannot establish retained transfer authority: {transfer.link}")
        token = _token(transfer.link)
        staging = transfer.link.parent / f".lifecycle-transfer-{operation}-{token[:16]}"
        recorder = _recorder(journal, token)
        saved = _read_evidence(journal, token, transfer)
        if saved is not None:
            resume_materialization(
                transfer, saved, verify=proof.verify, record_publication=recorder
            )
            continue
        _clear_staging(transfer, staging)
        materialize(
            transfer,
            verify=proof.verify,
            immutable=share,
            allow_copy=allow_copy,
            staging=staging,
            record_publication=recorder,
        )


def _scope_remains(directory: Path) -> bool:
    """Report whether the directory one retired transfer lived in still exists."""
    try:
        directory.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise OSError(error.errno, "Cannot inspect retention scope", str(directory)) from error
    return True


def _token(link: Path) -> str:
    """Key recovery evidence and staging by the consumer path, never by plan position."""
    return hashlib.sha256(os.fsencode(link)).hexdigest()


def _clear_staging(transfer: Transfer, staging: Path) -> None:
    """Discard this operation's unrecorded staging so a retry can stage again."""
    try:
        info = staging.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Retention staging is not a directory: {staging}")
    if Identity.observe(transfer.link) != transfer.link_identity:
        raise ValueError(f"Retention staging requires reconciliation: {staging}")
    with _directory(transfer.link.parent) as parent_fd:
        stage_fd = os.open(
            staging.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
        try:
            _clear_contents(stage_fd, staging)
            os.rmdir(staging.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            os.close(stage_fd)


def _clear_contents(descriptor: int, path: Path) -> None:
    """Remove only the plain files and directories this operation could have staged."""
    try:
        for name in sorted(os.listdir(descriptor)):
            mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                stage = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
                try:
                    _clear_contents(stage, path / name)
                finally:
                    os.close(stage)
                os.rmdir(name, dir_fd=descriptor)
            elif stat.S_ISREG(mode):
                os.unlink(name, dir_fd=descriptor)
            else:
                raise ValueError(f"Retention staging contains an unexpected entry: {path / name}")
        os.fsync(descriptor)
    except OSError as error:
        raise OSError(error.errno, "Cannot discard retention staging", str(path)) from error


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    if path != path.resolve(strict=True):
        raise ValueError(f"Redirected retention directory: {path}")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(descriptor), path.lstat()):
            raise ValueError(f"Retention directory changed: {path}")
        yield descriptor
        if not os.path.samestat(os.fstat(descriptor), path.lstat()):
            raise ValueError(f"Retention directory changed: {path}")
    finally:
        os.close(descriptor)


def _read_evidence(
    journal: DeletionJournal, token: str, transfer: Transfer
) -> TransferPublication | None:
    content = journal.read_evidence(token)
    if content is None:
        return None
    evidence = _decode_evidence(content)
    if evidence.link != transfer.link or evidence.previous_link != transfer.link_identity:
        raise ValueError(f"Retention transfer evidence is not for this artifact: {transfer.link}")
    return evidence


def _recorder(journal: DeletionJournal, token: str) -> Callable[[TransferPublication], None]:
    def record(evidence: TransferPublication) -> None:
        journal.record_evidence(token, _encode_evidence(evidence))

    return record


def _final_check(
    plan: RemovalPlan, proofs: dict[Path, RetainedTransferProof]
) -> Callable[[], None]:
    def verify() -> None:
        for path, _ in _targets(plan):
            _require_absent(path)
        for transfer in plan.transfers:
            proof = proofs.get(transfer.link)
            if proof is None:
                raise ValueError(f"Cannot establish retained transfer authority: {transfer.link}")
            proof.verify(transfer.link)
        remaining = plan_removal(
            plan.inventory.prefix,
            plan.inventory.models,
            plan.inventory.recipe,
            categories=plan.categories,
        )
        if (
            remaining.inventory.artifacts
            or remaining.inventory.user_data
            or remaining.transfers
            or remaining.blockers
        ):
            raise ValueError(
                "Removal left recipe-owned scope: "
                + "; ".join(
                    [
                        *(str(item.path) for item in remaining.inventory.artifacts),
                        *(str(item.link) for item in remaining.transfers),
                        *remaining.blockers,
                    ]
                )
            )

    return verify


def _require_absent(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise ValueError(f"Cannot verify removal of {path}: {error}") from error
    raise ValueError(f"Removal left a recipe-owned path: {path}")


def _encode_evidence(evidence: TransferPublication) -> bytes:
    document = {
        "schema": 1,
        "link": str(evidence.link),
        "previous_link": _identity_document(evidence.previous_link),
        "staging": str(evidence.staging),
        "staging_identity": [evidence.staging_identity[0], evidence.staging_identity[1]],
        "entries": [
            [str(name), _identity_document(identity)] for name, identity in evidence.entries
        ],
        "published": evidence.published,
    }
    return (json.dumps(document, sort_keys=True) + "\n").encode()


def _decode_evidence(content: bytes) -> TransferPublication:
    try:
        raw = json.loads(content)
        document = _mapping(raw, _EVIDENCE_KEYS, "retention transfer evidence")
        if document["schema"] != 1:
            raise ValueError("Unsupported retention transfer evidence schema")
        identity = document["staging_identity"]
        if not isinstance(identity, list) or len(identity) != 2:
            raise ValueError("Invalid retention staging identity")
        published = document["published"]
        if not isinstance(published, bool):
            raise ValueError("Invalid retention publication flag")
        entries: list[tuple[Path, Identity]] = []
        for item in cast("list[object]", document["entries"]):
            if not isinstance(item, list) or len(item) != 2:
                raise ValueError("Invalid retention payload entry")
            pair = cast("list[object]", item)
            name = pair[0]
            if not isinstance(name, str):
                raise ValueError("Invalid retention payload entry name")
            name_path = Path(name)
            if name_path.is_absolute() or ".." in name_path.parts:
                raise ValueError("Invalid retention payload entry name")
            entries.append((name_path, _decode_identity(pair[1])))
        if not entries:
            raise ValueError("Retention transfer evidence has no payload entries")
        return TransferPublication(
            Path(_text(document["link"], "retention link")),
            _decode_identity(document["previous_link"]),
            Path(_text(document["staging"], "retention staging")),
            (
                _number(identity[0], "retention staging identity"),
                _number(identity[1], "retention staging identity"),
            ),
            tuple(entries),
            published,
        )
    except (AssertionError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Invalid retention transfer evidence: {error}") from error


def _identity_document(identity: Identity) -> dict[str, int]:
    return {
        "device": identity.device,
        "inode": identity.inode,
        "mode": identity.mode,
        "mtime_ns": identity.mtime_ns,
        "size": identity.size,
    }


def _decode_identity(raw: object) -> Identity:
    document = _mapping(raw, _IDENTITY_KEYS, "retention identity")
    return Identity(
        *(_number(document[name], "retention identity") for name in sorted(_IDENTITY_KEYS))
    )


def _mapping(raw: object, keys: frozenset[str], label: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} is not an object")
    document = cast("dict[str, object]", raw)
    if frozenset(document) != keys:
        raise ValueError(f"{label} fields do not match the record shape")
    return document


def _text(raw: object, label: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Invalid {label}")
    return raw


def _number(raw: object, label: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"Invalid {label} value")
    return raw
