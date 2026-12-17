"""Single-authority launcher activation. The stable executable never lives inside a venv."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database import Maintenance, Store
from llm_recipes.infrastructure.rename import exclusive

from . import _files, _install, _shim, distribution
from ._shim import Pointer, Selection
from .distribution import Release

_PROBE = """
import sqlite3, sys
from contextlib import closing
from llm_recipes.infrastructure.database import schema
with closing(sqlite3.connect(sys.argv[1], uri=True, autocommit=True)) as db:
    db.execute('PRAGMA trusted_schema=OFF')
    db.execute('PRAGMA foreign_keys=ON')
    schema.validate_schema(db, sys.argv[2])
    print(schema.MIN_SCHEMA, schema.MAX_SCHEMA, schema.WRITER_SCHEMA)
"""


@dataclass(frozen=True)
class Status:
    entry: str
    active: Release
    previous: Release | None


@contextmanager
def _boundary() -> Iterator[None]:
    try:
        yield
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise Problem(Reason.CHANGED, "Unverifiable launcher or activation record") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot access launcher installation") from exc


def _existing(store: Store, identity: str) -> Pointer | None:
    try:
        state = _shim.read(store.authority)
    except FileNotFoundError:
        return None
    if state.store != identity or _shim.directory_id(state.entry.parent) != state.parent:
        raise Problem(Reason.CHANGED, "Launcher authority or entry directory changed")
    try:
        state.entry.lstat()
    except FileNotFoundError:
        return None
    state.check()
    return state


def _current(store: Store, identity: str, expected: str | None = None) -> Pointer:
    state = _existing(store, identity)
    if state is None:
        raise Problem(Reason.MISSING, "Managed launcher is not installed")
    if expected is not None and state.active.digest != expected:
        raise Problem(Reason.CHANGED, "Active launcher differs from the selected release")
    return state


def _release(store: Store, selection: Selection) -> Release:
    directory = selection.verify(store.authority)
    return distribution.inspect(directory / "release", selection.digest)


def _status(store: Store, state: Pointer) -> Status:
    return Status(
        str(state.entry),
        _release(store, state.active),
        _release(store, state.previous) if state.previous else None,
    )


def status(store: Store) -> Status:
    with _boundary(), store.read() as db:
        identity = str(db.execute("SELECT uuid FROM store").fetchone()[0])
        return _status(store, _current(store, identity))


def _write(path: Path, raw: bytes, mode: int) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _script(authority: Path, directory: Path) -> Path:
    base = Path(sys.base_prefix) / "bin/python3.14"
    if not base.is_file() or any(c.isspace() for c in str(base)) or len(bytes(base)) > 240:
        raise Problem(Reason.UNSUPPORTED, "A stable Python 3.14 interpreter path is required")
    path = directory / f".llm-recipes-{uuid4().hex}"
    script = Path(_shim.__file__).read_bytes()
    invocation = f"\nlaunch(Path({str(authority)!r}), {_shim.directory_id(authority)!r})\n"
    _write(path, f"#!{base} -ISB\n".encode() + script + invocation.encode(), 0o700)
    return path


def _probe(window: Maintenance, state: Pointer, path: Path) -> None:
    with TemporaryDirectory(dir=window.store.authority) as work:
        for selection in (state.active, state.previous):
            if selection is None:
                continue
            release = _release(window.store, selection)
            python = window.store.authority / selection.folder / "env/bin/python"
            try:
                result = _install._run(
                    Path(work),
                    str(python),
                    "-I",
                    "-B",
                    "-c",
                    _PROBE,
                    path.as_uri() + "?mode=ro",
                    window.identity,
                )
            except Problem as exc:
                raise Problem(Reason.UNSUPPORTED, "Launcher cannot open the database copy") from exc
            expected = f"{release.minimum} {release.maximum} {release.writer}"
            if result.strip() != expected.encode():
                raise Problem(Reason.CHANGED, "Installed database contract differs from manifest")


def _check_schema(window: Maintenance, *clients: Release | None) -> None:
    version, min_writer = window.version, window.min_writer
    for client in clients:
        if client is None:
            continue
        if not client.minimum <= version <= client.maximum or client.writer > version:
            raise Problem(Reason.UNSUPPORTED, "Launcher versions lack a shared schema range")
        if client.writer < min_writer:
            raise Problem(
                Reason.UNSUPPORTED,
                f"Launcher {client.digest[:12]} declares writer {client.writer}; "
                f"the store requires writer {min_writer}",
            )


def _switch(
    window: Maintenance, old: Pointer | None, state: Pointer, script: Path | None = None
) -> Status:
    store = window.store
    result = _status(store, state)
    _check_schema(window, result.active, result.previous)
    window.apply(window.version, lambda path: _probe(window, state, path))
    if _existing(store, window.identity) != old or _status(store, state) != result:
        raise Problem(Reason.CHANGED, "Activation inputs changed")
    staged = store.authority / f".activation-{uuid4().hex}"
    _write(staged, canonical(asdict(state)).encode(), 0o600)
    with _files.directory(store.authority) as root, _files.directory(state.entry.parent) as parent:
        window.check()
        if _shim.directory_id(state.entry.parent) != state.parent:
            raise Problem(Reason.CHANGED, "Launcher directory changed")
        if script:
            if _shim.entry_id(script) != state.script or os.path.lexists(state.entry):
                raise Problem(Reason.CONFLICT, "Launcher entry is no longer available")
        else:
            state.check()
        try:
            os.replace(staged, store.authority / "activation.json")
            os.fsync(root)
            if script:
                exclusive(parent, script.name, state.entry.name)
                os.fsync(parent)
            state.check()
        except (OSError, ValueError, Problem) as exc:
            raise Problem(Reason.UNCERTAIN, "Inspect launcher status before retrying") from exc
    return result


def install(
    store: Store, directory: Path, source: Path, expected: str, uv: Path, current: str = ""
) -> Status:
    """Install a trusted local kit or replace exactly the identified active release."""
    with _boundary(), store.maintenance() as window:
        parent = _shim.directory_id(directory)
        roots = store.roots
        for root in (store.authority, roots.config, roots.data, roots.state, roots.cache):
            if directory.is_relative_to(root) or root.is_relative_to(directory):
                raise Problem(Reason.CONFLICT, "Keep launcher commands separate from storage")
        old = _existing(store, window.identity)
        if old:
            if old.directory != str(directory):
                raise Problem(Reason.CONFLICT, "Managed launcher already installed elsewhere")
            if old.active.digest == expected:
                return _status(store, old)
            if old.active.digest != current:
                raise Problem(Reason.CHANGED, "Specify the current active digest to upgrade")
        elif current or os.path.lexists(directory / "llm-recipes"):
            raise Problem(Reason.CONFLICT, "Missing managed entry or conflicting launcher command")
        root = store.authority / f"release-{uuid4().hex}"
        previous = _release(store, old.active) if old else None
        distribution.stage(
            source,
            expected,
            root,
            uv,
            authorize=lambda active: _check_schema(window, active, previous),
        )
        active = Selection(root.name, expected, _shim.proof(root, expected))
        if old:
            return _switch(window, old, replace(old, active=active, previous=old.active))
        script = _script(store.authority, directory)
        state = Pointer(
            window.identity, str(directory), parent, _shim.entry_id(script), active, None
        )
        return _switch(window, None, state, script)


def rollback(store: Store, current: str, expected: str) -> Status:
    """Switch to the verified previous environment, never to an older database snapshot."""
    with _boundary(), store.maintenance() as window:
        state = _current(store, window.identity, current)
        if not state.previous or state.previous.digest != expected:
            raise Problem(Reason.CHANGED, "Previous release does not match rollback target")
        return _switch(window, state, replace(state, active=state.previous, previous=state.active))


def uninstall(store: Store, current: str) -> None:
    """Remove only the proven command. Keep packages, backups, authority and user data."""
    with _boundary(), store.maintenance() as window:
        state = _current(store, window.identity, current)
        with _files.directory(state.entry.parent) as parent:
            window.check()
            state.check()
            try:
                os.unlink(state.entry.name, dir_fd=parent)
                os.fsync(parent)
            except OSError as exc:
                raise Problem(Reason.UNCERTAIN, "Check launcher command after uninstall") from exc
