"""Stable machine-local locks shared by runtime builds and application installation."""

import fcntl
import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_guard(path: Path, *, exclusive: bool) -> Iterator[int]:
    """Hold a nonblocking lock outside artifact trees; yield its inheritable descriptor."""
    if path.parent.absolute() != path.parent.resolve():
        raise ValueError(f"Redirected lock directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.absolute() != path.parent.resolve():
        raise ValueError(f"Redirected lock directory: {path.parent}")
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"Operation is busy: {path.name}") from error
        yield descriptor
    finally:
        os.close(descriptor)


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


@contextmanager
def data_guard(models: Path, *, exclusive: bool) -> Iterator[int]:
    """Serialize managed changes to a data root, including reuse across its recipes."""
    if not models.is_absolute() or models != models.resolve():
        raise ValueError(f"Data root must be canonical: {models}")
    with file_guard(models / ".lifecycle.lock", exclusive=exclusive) as descriptor:
        yield descriptor
