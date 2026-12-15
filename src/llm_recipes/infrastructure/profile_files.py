"""First-use observations and explicit portable profile files."""

import os
import shutil
import stat
from pathlib import Path

from llm_recipes.application.profiles.workspace import Welcome
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.hardware import LinuxHost


def welcome(catalog: Catalog, host: LinuxHost) -> Welcome | None:
    if not catalog.empty():
        return None
    blockers = []
    try:
        devices = host.gpus()
        if not devices:
            blockers.append("No supported GPU detected")
    except Problem as error:
        devices = ()
        blockers.append(f"GPU: {error.detail}")
    try:
        memory = host.memory()
    except Problem as error:
        memory = None
        blockers.append(f"Host RAM: {error.detail}")
    root = catalog.store.roots.data
    try:
        free = shutil.disk_usage(root).free
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            blockers.append("Data directory access required")
    except OSError:
        free = None
        blockers.append("Data directory space unavailable")
    if not catalog.empty():
        return None
    return Welcome(catalog.identity, devices, memory, free, tuple(blockers))


def read_profile(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Problem(Reason.INVALID, "Expected a regular profile file")
            return stream.read((1 << 20) + 1)
    except (OSError, ValueError) as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot read portable profile") from exc


def write_profile(store: Store, path: Path, content: bytes) -> None:
    roots = store.roots
    protected = (store.authority, roots.state, roots.config, roots.data, roots.cache)
    try:
        path = path.absolute()
        if path.parent.resolve(strict=True) != path.parent or any(
            path.is_relative_to(root) for root in protected
        ):
            raise Problem(Reason.DENIED, "Choose a physical directory outside launcher storage")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(fd)
    except FileExistsError as exc:
        raise Problem(Reason.CONFLICT, "Choose a new output file") from exc
    except (OSError, ValueError) as exc:
        raise Problem(
            Reason.UNAVAILABLE, "Cannot export profile; check for incomplete output"
        ) from exc
