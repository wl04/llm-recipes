"""Detach and remove one approved entry under held scope and journal guards."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from atomic_rename import rename_without_replacement

RemovalState = Literal["pending", "detached", "completed"]


@dataclass(frozen=True)
class EntryIdentity:
    device: int
    inode: int
    kind: int

    @classmethod
    def observe(cls, info: os.stat_result) -> EntryIdentity:
        return cls(info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))


@dataclass(frozen=True)
class RemovalEntry:
    path: Path
    quarantine: Path
    parent: EntryIdentity
    target: EntryIdentity
    state: RemovalState = "pending"

    def __post_init__(self) -> None:
        if (
            not self.path.is_absolute()
            or not self.path.name
            or ".." in self.path.parts
            or self.path.name.startswith(".lifecycle-remove-")
            or self.quarantine.parent != self.path.parent
            or re.fullmatch(r"\.lifecycle-remove-[0-9a-f]{32}-[0-9]+", self.quarantine.name) is None
            or self.parent.kind != stat.S_IFDIR
            or self.target.kind not in {stat.S_IFDIR, stat.S_IFREG}
            or self.parent.device != self.target.device
            or self.state not in {"pending", "detached", "completed"}
        ):
            raise ValueError(f"Invalid approved removal entry: {self.path}")


def pin_removal_entry(
    path: Path, identity: tuple[int, int], *, operation: str, index: int
) -> RemovalEntry:
    """Pin the approved entry and its containing directory without mutating them."""
    parent = path.parent
    if not path.is_absolute() or parent != parent.resolve(strict=True):
        raise ValueError(f"Redirected removal parent: {parent}")
    with _open_directory(parent) as descriptor:
        current_parent = EntryIdentity.observe(os.fstat(descriptor))
        target = _observe(descriptor, path.name)
        if target is None or (target.device, target.inode) != identity:
            raise ValueError(f"Removal entry changed: {path}")
        quarantine = path.with_name(f".lifecycle-remove-{operation}-{index}")
        entry = RemovalEntry(path, quarantine, current_parent, target)
        _check_parent(entry, descriptor)
        if _observe(descriptor, quarantine.name) is not None:
            raise ValueError(f"Removal quarantine already exists: {quarantine}")
        return entry


def remove_entry(
    entry: RemovalEntry,
    *,
    record: Callable[[RemovalEntry], None],
    check_child: Callable[[Path, EntryIdentity], None] | None = None,
) -> None:
    """Continue an approved entry; sync each transition before advancing the journal.

    The caller excluded all writers to the approved scope and its quarantine, including
    uncoordinated processes using this user ID or open directory handles, and checked
    mounts and surviving references to both names. The journal callback must persist
    synchronously. Ambiguous observations never authorize deletion.
    If supplied, check_child must reject unapproved descendants before removal.
    """
    with _open_directory(entry.path.parent) as descriptor:
        _check_parent(entry, descriptor)
        if entry.state == "pending":
            _detach(entry, descriptor)
            entry = replace(entry, state="detached")
            record(entry)
        if entry.state == "detached":
            _check_parent(entry, descriptor)
            _remove_quarantine(entry, descriptor, check_child)
            os.fsync(descriptor)
            _check_absent(entry, descriptor)
            entry = replace(entry, state="completed")
            record(entry)
        _check_absent(entry, descriptor)


def _detach(entry: RemovalEntry, descriptor: int) -> None:
    approved = _observe(descriptor, entry.path.name)
    quarantine = _observe(descriptor, entry.quarantine.name)
    if approved == entry.target and quarantine is None:
        if entry.target.kind == stat.S_IFDIR:
            with _open_directory(entry.path.name, parent=descriptor) as target:
                _check_target_directory(target, entry.path, entry.target)
        _check_parent(entry, descriptor)
        rename_without_replacement(descriptor, entry.path.name, entry.quarantine.name)
    elif approved is not None or quarantine not in {None, entry.target}:
        raise ValueError(f"Removal entry changed: {entry.path}")
    elif quarantine is None:
        raise ValueError(f"Cannot establish removal detachment: {entry.path}")
    os.fsync(descriptor)
    _check_parent(entry, descriptor)
    if _observe(descriptor, entry.path.name) is not None or (
        _observe(descriptor, entry.quarantine.name) != entry.target
    ):
        raise ValueError(f"Cannot establish removal detachment: {entry.path}")


def _remove_quarantine(
    entry: RemovalEntry,
    descriptor: int,
    check_child: Callable[[Path, EntryIdentity], None] | None,
) -> None:
    quarantine = _observe(descriptor, entry.quarantine.name)
    if _observe(descriptor, entry.path.name) is not None or quarantine not in {None, entry.target}:
        raise ValueError(f"Removal entry changed: {entry.path}")
    if quarantine is not None:
        _remove_child(descriptor, entry.quarantine, quarantine, check_child)


def _remove_child(
    parent: int,
    path: Path,
    identity: EntryIdentity,
    check_child: Callable[[Path, EntryIdentity], None] | None,
) -> None:
    name = path.name
    if check_child is not None:
        check_child(path, identity)
    _check_named_directory(parent, path.parent)
    if _observe(parent, name) != identity:
        raise ValueError(f"Removal entry changed: {path}")
    if identity.kind != stat.S_IFDIR:
        try:
            os.unlink(name, dir_fd=parent)
        except OSError as error:
            raise OSError(error.errno, "Cannot unlink removal entry", str(path)) from error
        return
    with _open_directory(name, parent=parent) as directory:
        _check_target_directory(directory, path, identity)
        try:
            children = os.listdir(directory)
        except OSError as error:
            raise OSError(error.errno, "Cannot inspect removal directory", str(path)) from error
        for child in children:
            observed = _observe(directory, child)
            if observed is None or observed.device != identity.device:
                raise ValueError(f"Unavailable or mounted removal entry: {path / child}")
            _remove_child(directory, path / child, observed, check_child)
        os.fsync(directory)
        _check_target_directory(directory, path, identity)
        _check_named_directory(parent, path.parent)
        if _observe(parent, name) != identity:
            raise ValueError(f"Removal entry changed: {path}")
        try:
            os.rmdir(name, dir_fd=parent)
        except OSError as error:
            raise OSError(error.errno, "Cannot retire removal directory", str(path)) from error


def _check_target_directory(descriptor: int, path: Path, identity: EntryIdentity) -> None:
    if EntryIdentity.observe(os.fstat(descriptor)) != identity:
        raise ValueError(f"Removal entry changed: {path}")
    _check_named_directory(descriptor, path)


def has_safe_directory_permissions(info: os.stat_result) -> bool:
    """Whether an owned directory excludes group and other writers."""
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    )


def _check_named_directory(descriptor: int, path: Path) -> None:
    info = os.fstat(descriptor)
    if path != path.resolve(strict=True) or not os.path.samestat(info, path.lstat()):
        raise ValueError(f"Removal directory changed: {path}")
    if not has_safe_directory_permissions(info):
        raise ValueError(f"Removal directory permits uncoordinated writes: {path}")


def _check_parent(entry: RemovalEntry, descriptor: int) -> None:
    if EntryIdentity.observe(os.fstat(descriptor)) != entry.parent:
        raise ValueError(f"Removal parent changed: {entry.path.parent}")
    _check_named_directory(descriptor, entry.path.parent)


def _check_absent(entry: RemovalEntry, descriptor: int) -> None:
    _check_parent(entry, descriptor)
    if _observe(descriptor, entry.path.name) is not None or (
        _observe(descriptor, entry.quarantine.name) is not None
    ):
        raise ValueError(f"Removal entry remains: {entry.path}")


@contextmanager
def _open_directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _observe(parent: int, name: str) -> EntryIdentity | None:
    try:
        return EntryIdentity.observe(os.stat(name, dir_fd=parent, follow_symlinks=False))
    except FileNotFoundError:
        return None
