"""Stable machine-local locks shared by runtime builds and application installation."""

import fcntl
import hashlib
import os
import pwd
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from paths import create_managed_directory


class OperationBusy(ValueError):
    """Another process holds the requested lifecycle guard."""


def conflicting_flock(guards: Mapping[Path, bool]) -> Path | None:
    """Observe a conflicting Linux flock without acquiring or creating a guard."""
    identities = {}
    for path, exclusive in guards.items():
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unexpected lock file: {path}")
        key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
        identities[key] = (path, exclusive)
    if not identities:
        return None
    # Only granted FLOCK entries have this field order; waiting entries include an arrow.
    with Path("/proc/locks").open() as locks:
        for line in locks:
            row = line.split()
            if len(row) >= 8 and row[1] == "FLOCK" and row[5] in identities:
                path, exclusive = identities[row[5]]
                if exclusive or row[3] == "WRITE":
                    return path
    return None


@contextmanager
def file_guard(path: Path, *, exclusive: bool) -> Iterator[int]:
    """Hold a nonblocking lock outside artifact trees; yield its inheritable descriptor."""
    if path.parent.absolute() != path.parent.resolve():
        raise ValueError(f"Redirected lock directory: {path.parent}")
    create_managed_directory(path.parent)
    if path.parent.absolute() != path.parent.resolve():
        raise ValueError(f"Redirected lock directory: {path.parent}")
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _lock_descriptor(path, descriptor, exclusive=exclusive)
        yield descriptor
    finally:
        os.close(descriptor)


def _lock_descriptor(path: Path, descriptor: int, *, exclusive: bool) -> None:
    opened = os.fstat(descriptor)
    named = path.lstat()
    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
        named.st_dev,
        named.st_ino,
    ):
        raise ValueError(f"Unexpected lock file identity: {path}")
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise OperationBusy(f"Operation is busy: {path.name}") from error
    named = path.lstat()
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise ValueError(f"Lock file replaced during acquisition: {path}")


def _image_key(image: str) -> str:
    first, separator, remainder = image.partition("/")
    if separator and (
        "." in first or ":" in first or first == "localhost" or first != first.lower()
    ):
        registry, repository = first.lower(), remainder
    else:
        registry, repository = "docker.io", image
    if registry == "index.docker.io":
        registry = "docker.io"
    if registry == "docker.io" and "/" not in repository:
        repository = "library/" + repository
    if ":" not in repository.rsplit("/", 1)[-1]:
        repository += ":latest"
    return hashlib.sha256(f"{registry}/{repository}".encode()).hexdigest()


@contextmanager
def build_guard(prefix: Path, image: str) -> Iterator[tuple[int, ...]]:
    """Acquire installation protection before the per-image mutation lock."""
    prefix = prefix.expanduser().resolve()
    key = _image_key(image)
    with (
        file_guard(prefix / ".install.lock", exclusive=False) as installation,
        file_guard(prefix / "locks/images" / f"{key}.lock", exclusive=True) as image_lock,
    ):
        yield installation, image_lock


def _publication_lock_root() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() / ".local/state/llm-recipes/image-locks"


@contextmanager
def image_publication_guard(image: str) -> Iterator[int]:
    """Exclude publishers in this account across all installation prefixes."""
    lock = _publication_lock_root() / f"{_image_key(image)}.lock"
    with file_guard(lock, exclusive=True) as descriptor:
        yield descriptor


def data_root_identity(models: Path) -> tuple[int, int]:
    if models.resolve(strict=True) != models:
        raise ValueError(f"Data root must be canonical: {models}")
    info = models.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Data root must be a directory: {models}")
    return info.st_dev, info.st_ino


def require_data_root(models: Path, expected: tuple[int, int]) -> None:
    if data_root_identity(models) != expected:
        raise ValueError("Data directory changed; review candidate tests again")


@contextmanager
def data_guard(
    models: Path,
    *,
    exclusive: bool,
    inherited: int | None = None,
    expected_identity: tuple[int, int] | None = None,
) -> Iterator[int]:
    """Serialize managed changes to a data root, including reuse across its recipes."""
    if not models.is_absolute() or models != models.resolve():
        raise ValueError(f"Data root must be canonical: {models}")
    lock = models / ".lifecycle.lock"
    if expected_identity is not None:
        require_data_root(models, expected_identity)
    if inherited is not None:
        if inherited <= 2:
            raise ValueError("Invalid inherited data guard descriptor")
        _lock_descriptor(lock, inherited, exclusive=exclusive)
        if expected_identity is not None:
            require_data_root(models, expected_identity)
        yield inherited
        return
    if expected_identity is None:
        with file_guard(lock, exclusive=exclusive) as descriptor:
            yield descriptor
        return
    root = os.open(models, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(root)
        if (info.st_dev, info.st_ino) != expected_identity:
            raise ValueError("Data directory changed; review candidate tests again")
        descriptor = os.open(lock.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=root)
        try:
            _lock_descriptor(lock, descriptor, exclusive=exclusive)
            require_data_root(models, expected_identity)
            yield descriptor
        finally:
            os.close(descriptor)
    finally:
        os.close(root)


@contextmanager
def baseline_guard(prefix: Path, *, exclusive: bool) -> Iterator[int]:
    """Protect baseline outputs whose paths can be outside the selected data root."""
    lock = prefix.expanduser().resolve() / "locks/baseline-writers.lock"
    with file_guard(lock, exclusive=exclusive) as descriptor:
        yield descriptor


def trial_guard_path(prefix: Path) -> Path:
    return prefix.expanduser().resolve() / "locks/trial-writers.lock"


@contextmanager
def trial_guard(prefix: Path, *, exclusive: bool) -> Iterator[int]:
    """Coordinate trial worktrees and their data across checkout boundaries."""
    with file_guard(trial_guard_path(prefix), exclusive=exclusive) as descriptor:
        yield descriptor


def run_with_guard(
    command: list[str],
    *,
    pass_fds: tuple[int, ...],
    child_fds: tuple[int, ...] = (),
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run a private interpreter waiter that retains guards across sudo."""
    waiter = [
        sys.executable,
        "-c",
        "import signal, subprocess, sys; "
        "signal.signal(signal.SIGINT, lambda *_: None); "
        f"sys.exit(subprocess.run(sys.argv[1:], pass_fds={child_fds!r}, check=False).returncode)",
    ]
    # A front-end interrupt must not kill the process retaining the descriptors.
    with subprocess.Popen([*waiter, *command], pass_fds=pass_fds, cwd=cwd, env=env) as process:
        return process.wait()
