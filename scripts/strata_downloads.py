"""Verify and stage locked model files on the host or in preparation."""

import hashlib
import os
import re
import stat
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal
from urllib.parse import quote

from atomic_rename import rename_without_replacement
from lifecycle_locks import require_data_root
from model_artifacts import artifact_path


@dataclass(frozen=True)
class StrataDownload:
    path: Path
    repository: str
    revision: str
    filename: str
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        validate_download_pin(
            self.path,
            self.repository,
            self.revision,
            self.filename,
            self.size_bytes,
            self.sha256,
            "sha256",
        )

    @property
    def identity(self) -> tuple[str, str, str, int, str]:
        return self.repository, self.revision, self.filename, self.size_bytes, self.sha256


ChecksumKind = Literal["sha256", "git_blob_sha1"]


def validate_download_pin(
    path: Path,
    repository: str,
    revision: str,
    filename: str,
    size: int,
    digest: str,
    checksum_kind: ChecksumKind,
) -> None:
    if (
        not valid_hub_revision(repository, revision)
        or PurePosixPath(filename).name != path.name
        or any(
            part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
            for part in filename.split("/")
        )
        or checksum_kind not in ("sha256", "git_blob_sha1")
        or not re.fullmatch(
            r"[a-f0-9]{64}" if checksum_kind == "sha256" else r"[a-f0-9]{40}", digest
        )
        or type(size) is not int
        or size <= 0
    ):
        raise ValueError("Invalid locked file download identity")


def valid_hub_revision(repository: str, revision: str) -> bool:
    return bool(
        re.fullmatch(r"[\w.-]+/[\w.-]+", repository, flags=re.ASCII)
        and all(part not in (".", "..") for part in repository.split("/"))
        and re.fullmatch(r"[a-f0-9]{40}", revision)
    )


def fetch_strata_source(models: Path, source: StrataDownload, *, identity: tuple[int, int]) -> None:
    """Fetch one approved source under the caller's exclusive data-root guard."""
    fetch_locked_file(
        models,
        source.path,
        source.repository,
        source.revision,
        source.filename,
        source.size_bytes,
        source.sha256,
        "sha256",
        identity=identity,
    )


def fetch_locked_file(
    models: Path,
    path: Path,
    repository: str,
    revision: str,
    filename: str,
    size: int,
    digest: str,
    checksum_kind: ChecksumKind,
    *,
    identity: tuple[int, int],
    stage_outside_bundle: bool = False,
) -> None:
    """Fetch one exact Hub file without following or replacing an existing artifact."""
    validate_download_pin(path, repository, revision, filename, size, digest, checksum_kind)
    require_data_root(models, identity)
    relative = path.relative_to(models)
    path = artifact_path(models, relative.as_posix())
    url = f"https://huggingface.co/{repository}/resolve/{revision}/{quote(filename, safe='/')}"
    # EXL3 requires an exact flat inventory; incomplete bytes cannot live in the bundle.
    stage_parent = (
        _destination(models, relative.parent.parent, identity=identity)
        if stage_outside_bundle
        else nullcontext()
    )
    with (
        _destination(models, relative.parent, identity=identity) as directory,
        stage_parent as stage_dir,
    ):
        partial = path.parent.parent / f".{path.parent.name}.{path.name}.{digest}.part"
        _download(
            url,
            path,
            size,
            digest,
            directory,
            allow_download=True,
            check_root=lambda: require_data_root(models, identity),
            checksum_kind=checksum_kind,
            staging=None if stage_dir is None else (stage_dir, partial),
        )


@contextmanager
def _destination(
    root: Path, relative: Path, *, identity: tuple[int, int] | None = None
) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        if identity is not None:
            info = os.fstat(directory)
            if (info.st_dev, info.st_ino) != identity:
                raise ValueError("Data directory changed; review candidate tests again")
        for part in relative.parts:
            with suppress(FileExistsError):
                os.mkdir(part, dir_fd=directory)
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def verify(path: Path, size: int, digest: str) -> None:
    """Check both the expected size and SHA-256; preserve invalid files for inspection."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        _verify_file(stream, path, size, digest, "sha256")


def download(url: str, path: Path, size: int, digest: str, *, allow_download: bool = True) -> None:
    """Resume a staged download and publish only verified bytes."""
    path = artifact_path(path.parent, path.name)
    with _destination(path.parent, Path()) as directory:
        _download(url, path, size, digest, directory, allow_download=allow_download)


def _open_file(directory: int, name: str, flags: int) -> int:
    return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)


def _verify_file(
    stream: BinaryIO,
    path: Path,
    size: int,
    digest: str,
    checksum_kind: ChecksumKind,
) -> None:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        raise ValueError(f"Size mismatch: {path}; expected {size} bytes")
    print(f"Verifying {path.name}…", flush=True)
    stream.seek(0)
    checksum = hashlib.new("sha256" if checksum_kind == "sha256" else "sha1")
    if checksum_kind == "git_blob_sha1":
        checksum.update(f"blob {size}\0".encode())
    while block := stream.read(8 * 1024 * 1024):
        checksum.update(block)
    if checksum.hexdigest() != digest:
        label = "SHA-256" if checksum_kind == "sha256" else "Git blob SHA-1"
        raise ValueError(f"{label} checksum mismatch: {path}; move the file aside before retrying")


def _download(
    url: str,
    path: Path,
    size: int,
    digest: str,
    directory: int,
    *,
    allow_download: bool,
    check_root: Callable[[], None] | None = None,
    checksum_kind: ChecksumKind = "sha256",
    staging: tuple[int, Path] | None = None,
) -> None:
    stage_dir, partial = staging or (directory, path.with_name(path.name + ".part"))

    def check_destination() -> None:
        if check_root is not None:
            check_root()
        for folder, descriptor in ((path.parent, directory), (partial.parent, stage_dir)):
            try:
                current = folder.stat(follow_symlinks=False)
            except FileNotFoundError as error:
                raise ValueError(f"Download destination changed: {folder}") from error
            if not os.path.samestat(current, os.fstat(descriptor)):
                raise ValueError(f"Download destination changed: {folder}")

    check_destination()
    try:
        existing = _open_file(directory, path.name, os.O_RDONLY)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(existing, "rb") as stream:
            _verify_file(stream, path, size, digest, checksum_kind)
            if stage_dir != directory:
                os.fsync(stream.fileno())
                os.fsync(directory)
                os.fsync(stage_dir)
        return
    if not allow_download:
        raise ValueError(f"Unapproved download {path}; preview again")

    flags = os.O_RDWR | os.O_APPEND
    try:
        staged = _open_file(stage_dir, partial.name, flags)
    except FileNotFoundError:
        staged = _open_file(stage_dir, partial.name, flags | os.O_CREAT | os.O_EXCL)
    with os.fdopen(staged, "r+b") as output:
        info = os.fstat(staged)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe partial download: {partial}")
        if info.st_size > size:
            raise ValueError(f"Oversized partial download: {partial}")
        if info.st_size < size:
            _fetch(url, path.name, size, info.st_size, output, check_destination)
            output.flush()
        _verify_file(output, partial, size, digest, checksum_kind)
        os.fsync(staged)
        check_destination()
        _publish(directory, stage_dir, staged, partial, path, size, digest, checksum_kind)
        check_destination()


def _fetch(
    url: str,
    name: str,
    size: int,
    offset: int,
    output: BinaryIO,
    check_destination: Callable[[], None],
) -> None:
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    request = urllib.request.Request(url, headers=headers)
    print(f"Downloading {name}: {offset:,}/{size:,} bytes", flush=True)
    with urllib.request.urlopen(request, timeout=120) as response:
        if offset and (
            response.status != 206
            or response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}"
        ):
            raise ValueError(f"Server did not honor the resume range for {name}")
        check_destination()
        reported = offset
        while block := response.read(8 * 1024 * 1024):
            if offset + len(block) > size:
                raise ValueError(f"Response exceeds locked file size: {name}")
            output.write(block)
            offset += len(block)
            if offset - reported >= 1024**3:
                print(f"{name}: {offset:,}/{size:,} bytes", flush=True)
                reported = offset


def _publish(
    directory: int,
    stage_dir: int,
    staged: int,
    partial: Path,
    path: Path,
    size: int,
    digest: str,
    checksum_kind: ChecksumKind,
) -> None:
    if stage_dir != directory:
        _publish_bundle_file(
            directory, stage_dir, staged, partial, path, size, digest, checksum_kind
        )
        return
    # Link the verified inode, not whatever currently has the staging name.
    try:
        os.link(f"/proc/self/fd/{staged}", path.name, dst_dir_fd=directory, follow_symlinks=True)
    except FileExistsError:
        with os.fdopen(_open_file(directory, path.name, os.O_RDONLY), "rb") as stream:
            _verify_file(stream, path, size, digest, checksum_kind)
    _require_download_name(stage_dir, partial, os.fstat(staged))
    try:
        os.unlink(partial.name, dir_fd=stage_dir)
    except FileNotFoundError as error:
        raise ValueError(f"Partial download disappeared: {partial}") from error
    os.fsync(directory)


def _publish_bundle_file(
    directory: int,
    stage_dir: int,
    staged: int,
    partial: Path,
    path: Path,
    size: int,
    digest: str,
    checksum_kind: ChecksumKind,
) -> None:
    # Bundles reject extra links. The move must never leave both names live after interruption.
    current = os.fstat(staged)
    _require_download_name(stage_dir, partial, current, single_link=True)
    try:
        rename_without_replacement(
            stage_dir, partial.name, path.name, destination_directory=directory
        )
    except FileExistsError:
        with os.fdopen(_open_file(directory, path.name, os.O_RDONLY), "rb") as stream:
            _verify_file(stream, path, size, digest, checksum_kind)
        # Retain the staged inode if an outside writer supplied the destination.
    else:
        _require_download_name(directory, path, current, single_link=True)
    os.fsync(directory)
    os.fsync(stage_dir)


def _require_download_name(
    directory: int, path: Path, expected: os.stat_result, *, single_link: bool = False
) -> None:
    try:
        observed = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError(f"Download entry disappeared: {path}") from error
    if not os.path.samestat(observed, expected) or (single_link and observed.st_nlink != 1):
        raise ValueError(f"Download entry changed: {path}")
