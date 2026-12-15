"""Descriptor-relative physical cleanup under the caller's exclusive removal intent."""

import hashlib
import os
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.removal import _files_linux
from llm_recipes.infrastructure.removal._files_manifest import (
    Entry,
    Store,
    child,
    inventory,
    opened,
    require,
)


@dataclass(frozen=True)
class Plan:
    path: Path
    size: int
    proof: str


def inspect(data: Path, path: Path) -> Plan:
    """Capture the approved physical scope, not evidence of ownership."""
    try:
        with opened(data, path) as store:
            entries = inventory(store, path.name)
            size = sum(entry.size for entry in entries if not entry.directory)
            return Plan(path, size, store.proof(entries))
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Removal target missing") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect removal target") from exc


def objects(data: Path, path: Path, proof: str) -> frozenset[tuple[int, int]]:
    """Return all approved inodes, including aliases that a bind mount could reach."""
    try:
        with opened(data, path) as store:
            return frozenset((store.roots[1], item.inode) for item in store.approved(proof))
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot check approved storage identities") from exc


def _present(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _verify_remaining(approved: list[Entry], live: list[Entry], *, recover: bool) -> None:
    removed = len(approved) - len(live)
    require(removed >= 0 if recover else removed == 0)
    affected = {entry.parent for entry in approved[:removed]}
    for original, current in zip(approved[removed:], live, strict=True):
        # Rename changes only the root ctime. Directories change when a child is
        # removed, or when made writable immediately before the next removal.
        expected = original
        if not expected.name:
            expected = expected._replace(ctime=current.ctime)
        if expected.directory and expected.name in affected:
            expected = expected._replace(
                mode=stat.S_IFDIR | 0o700,
                ctime=current.ctime,
                mtime=current.mtime,
                size=current.size,
            )
        elif (
            recover
            and expected.directory
            and live[0].name
            and expected.name == live[0].parent
            and current.mode == stat.S_IFDIR | 0o700
            and expected.mode != current.mode
        ):
            expected = expected._replace(mode=current.mode, ctime=current.ctime)
        require(expected == current)


def _erase(store: Store, quarantine: str, live: list[Entry], guard: Callable[[], None]) -> None:
    # Only names obtained from the live fd traversal reach filesystem calls.
    remaining = {entry.name: entry for entry in live}
    for item in live:
        while True:
            guard()
            store.check()
            require(not _present(store.fd, store.path.name))
            with ExitStack() as stack:
                parent = store.fd
                relative = ""
                component = quarantine
                for part in item.name.split("/") if item.name else ():
                    parent = stack.enter_context(child(parent, component))
                    require(store.stamp(parent, relative) == remaining[relative])
                    relative = f"{relative}/{part}" if relative else part
                    component = part
                expected = remaining[item.name]
                fd = stack.enter_context(child(parent, component))
                require(store.stamp(fd, item.name, expected.sha256) == expected)
                if item.name and not remaining[item.parent].mode & stat.S_IWUSR:
                    os.fchmod(parent, 0o700)
                    os.fsync(parent)
                    remaining[item.parent] = store.stamp(parent, item.parent)
                    continue
                try:
                    if expected.directory:
                        os.rmdir(component, dir_fd=parent)
                    else:
                        os.unlink(component, dir_fd=parent)
                    os.fsync(parent)
                except OSError as exc:
                    raise Problem(Reason.UNCERTAIN, "Quarantine entry removal unconfirmed") from exc
                require(not _present(parent, component))
                if item.name:
                    remaining[item.parent] = store.stamp(parent, item.parent)
                break


def remove(
    data: Path,
    path: Path,
    proof: str,
    guard: Callable[[], None],
    *,
    recover: bool = False,
) -> None:
    """Reconcile only a committed intent. Recovery never quarantines the original."""
    dispatched = recover
    try:
        with opened(data, path) as store:
            approved = store.approved(proof)
            quarantine = ".removing-" + hashlib.sha256(proof.encode()).hexdigest()
            if not recover or _present(store.fd, path.name):
                require(not _present(store.fd, quarantine))
                require(inventory(store, path.name, approved) == approved)
                if not recover:
                    guard()
                    store.check()
                # Hashing can outlive authority. Recheck all stamps after the guard.
                require(inventory(store, path.name, approved, metadata_only=True) == approved)
                require(not _present(store.fd, quarantine))
                if recover:
                    dispatched = False
                    raise Problem(Reason.FAILED, "Removal was not dispatched")
                dispatched = True
                _files_linux.quarantine(store.fd, path.name, quarantine)
            os.fsync(store.fd)
            store.check()
            require(not _present(store.fd, path.name))
            if not recover or _present(store.fd, quarantine):
                live = inventory(store, quarantine, approved)
                _verify_remaining(approved, live, recover=recover)
                _erase(store, quarantine, live, guard)
            store.check()
            require(not _present(store.fd, path.name) and not _present(store.fd, quarantine))
    except (OSError, Problem) as exc:
        if dispatched:
            raise Problem(Reason.UNCERTAIN, "Cannot confirm physical removal") from exc
        if isinstance(exc, Problem):
            raise
        raise Problem(Reason.CHANGED, "Removal target unavailable") from exc
