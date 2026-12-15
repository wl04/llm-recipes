"""Prepare and observe the approved shared Radiance model on the host."""

import argparse
import errno
import hashlib
import json
import os
import re
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from http.client import HTTPException, HTTPMessage, HTTPResponse
from pathlib import Path
from typing import IO, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from atomic_rename import rename_without_replacement
from lifecycle_locks import data_guard
from private_records import replace_private_record
from recipe_ids import canonical_recipe_id

LOCK_PATH = Path("config/models.lock.json")
_MODEL_ID = "qwen4-35b-a3b-radiance-iq4r-v4"
_REPOSITORY = "StillDeadcode/qwen4-35b-a3b-iqr-v4"
_RECEIPT_NAME = "radiance-model.json"
_STORAGE_HOSTS = {
    "cas-bridge.xethub.hf.co",
    "cdn-lfs.huggingface.co",
    "cdn-lfs.hf.co",
    "cdn-lfs-us-1.hf.co",
    "cdn-lfs-eu-1.hf.co",
}
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_METADATA_LIMIT = 4096
_CHUNK_SIZE = 4 * 1024 * 1024


@dataclass(frozen=True)
class RadianceModel:
    revision: str
    filename: str
    size_bytes: int
    sha256: str
    lock_sha256: str

    @property
    def relative_path(self) -> Path:
        return Path("models") / _MODEL_ID / self.filename

    def path(self, models: Path) -> Path:
        return models / self.relative_path

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{_REPOSITORY}/resolve/{self.revision}/{self.filename}"


@contextmanager
def _directory(path: Path, *, create: bool = False) -> Iterator[int]:
    path = path.absolute()
    if ".." in path.parts:
        raise ValueError(f"Noncanonical Radiance directory: {path}")
    # Walk from the filesystem root so intermediate links cannot redirect a later open.
    descriptor = os.open(path.anchor, _DIRECTORY)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, _DIRECTORY, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise FileNotFoundError(f"Missing Radiance directory: {path}") from None
                os.mkdir(part, mode=0o700, dir_fd=descriptor)
                os.fsync(descriptor)
                child = os.open(part, _DIRECTORY, dir_fd=descriptor)
            except OSError as error:
                if error.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise ValueError(f"Redirected or not a directory: {path}") from None
                raise
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _file_info(directory: int, path: Path) -> os.stat_result:
    try:
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        raise FileNotFoundError(f"Missing Radiance file: {path}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Expected a regular file with one link: {path}")
    return info


@contextmanager
def _regular_file(directory: int, path: Path) -> Iterator[IO[bytes]]:
    info = _file_info(directory, path)
    try:
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Redirected Radiance file: {path}") from None
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(info):
            raise ValueError(f"Radiance file changed while opening: {path}")
        yield stream


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate Radiance metadata key: {key}")
        result[key] = value
    return result


def _read_metadata(directory: int, path: Path) -> tuple[bytes, tuple[int, ...]]:
    with _regular_file(directory, path) as stream:
        identity = _identity(os.fstat(stream.fileno()))
        content = stream.read(_METADATA_LIMIT + 1)
        if len(content) > _METADATA_LIMIT:
            raise ValueError(f"Radiance metadata is too large: {path}")
        if _identity(_file_info(directory, path)) != identity:
            raise ValueError(f"Radiance metadata changed while reading: {path}")
    return content, identity


def _decode_metadata(content: bytes, path: Path) -> object:
    try:
        return json.loads(content, object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as error:
        raise ValueError(f"Invalid Radiance metadata: {path}") from error


def load_model(recipe_directory: Path, *, lock_sha256: str | None = None) -> RadianceModel:
    """Read and validate the lock, optionally requiring its approved byte digest."""
    path = recipe_directory / LOCK_PATH
    with _directory(path.parent) as directory:
        content, _ = _read_metadata(directory, path)
    digest = hashlib.sha256(content).hexdigest()
    if lock_sha256 is not None and digest != lock_sha256:
        raise ValueError(f"Radiance approved lock changed: {path}; preview preparation again")
    lock = _decode_metadata(content, path)
    if (
        not isinstance(lock, dict)
        or set(lock) != {"model_id", "repository", "revision", "files"}
        or lock["model_id"] != _MODEL_ID
        or lock["repository"] != _REPOSITORY
        or not isinstance(revision := lock["revision"], str)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or not isinstance(files := lock["files"], list)
        or len(files) != 1
    ):
        raise ValueError(f"Invalid Radiance model lock: {path}")
    file = files[0]
    if (
        not isinstance(file, dict)
        or set(file) != {"path", "size_bytes", "sha256"}
        or not isinstance(filename := file["path"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,155}\.rad", filename)
        or type(size := file["size_bytes"]) is not int
        or size <= 0
        or not isinstance(sha256 := file["sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", sha256)
    ):
        raise ValueError(f"Invalid locked Radiance .rad file: {path}")
    return RadianceModel(revision, filename, size, sha256, digest)


def receipt_path(recipe_directory: Path, models: Path) -> Path:
    recipe_id = canonical_recipe_id(recipe_directory.name)
    return models / "recipes" / recipe_id / "prepared" / _RECEIPT_NAME


@dataclass(frozen=True)
class _Receipt:
    record_identity: tuple[int, ...]
    model_identity: tuple[int, ...]


def _read_receipt(directory: int, path: Path, model: RadianceModel) -> _Receipt | None:
    try:
        content, identity = _read_metadata(directory, path)
    except FileNotFoundError:
        return None
    record = _decode_metadata(content, path)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema_version", "lock_sha256", "model_identity"}
        or type(record["schema_version"]) is not int
        or record["schema_version"] != 1
        or record["lock_sha256"] != model.lock_sha256
        or not isinstance(values := record["model_identity"], list)
        or len(values) != 5
        or any(type(value) is not int for value in values)
        or values[2] != model.size_bytes
    ):
        raise ValueError(f"Invalid Radiance preparation receipt: {path}")
    return _Receipt(identity, tuple(values))


def _check_size(model: RadianceModel, actual: int) -> None:
    if actual != model.size_bytes:
        raise ValueError(f"Incorrect Radiance model size: {model.filename} ({actual} bytes)")


def _local_identity(stream: IO[bytes], model: RadianceModel) -> tuple[int, ...]:
    info = os.fstat(stream.fileno())
    _check_size(model, info.st_size)
    return _identity(info)


def model_requires_download(model: RadianceModel, models: Path) -> bool:
    """Check for absent bytes without reading weights or following redirected paths."""
    path = model.path(models)
    try:
        with _directory(path.parent) as directory, _regular_file(directory, path) as stream:
            _local_identity(stream, model)
    except FileNotFoundError:
        return True
    return False


def _checksum(
    read: Callable[[int], bytes],
    model: RadianceModel,
    *,
    stage: IO[bytes] | None = None,
    check_cancel: Callable[[], None] = lambda: None,
) -> None:
    size = 0
    digest = hashlib.sha256()
    while True:
        check_cancel()
        chunk = read(min(_CHUNK_SIZE, model.size_bytes - size + 1))
        if not chunk:
            break
        size += len(chunk)
        if size > model.size_bytes:
            _check_size(model, size)
        digest.update(chunk)
        if stage is not None:
            stage.write(chunk)
    _check_size(model, size)
    if digest.hexdigest() != model.sha256:
        raise ValueError(f"Radiance model SHA-256 differs from the lock: {model.filename}")


def inspect_model(recipe_directory: Path, models: Path, *, verify: bool = False) -> Path:
    """Observe the receipt and file metadata; only explicit verification reads weights."""
    model = load_model(recipe_directory)
    receipt = receipt_path(recipe_directory, models)
    try:
        with _directory(receipt.parent) as directory:
            record = _read_receipt(directory, receipt, model)
    except FileNotFoundError:
        record = None
    path = model.path(models)
    with _directory(path.parent) as directory, _regular_file(directory, path) as stream:
        identity = _local_identity(stream, model)
        if record is None:
            raise FileNotFoundError(f"Missing Radiance preparation receipt: {receipt}")
        if record.model_identity != identity:
            raise FileNotFoundError(f"Radiance model needs local verification: {path}")
        if verify:
            _checksum(stream.read, model)
        _require_current_file(directory, path, identity)
    return path


class _StorageRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> Request | None:
        destination = urlsplit(newurl)
        if (
            destination.scheme != "https"
            or destination.hostname not in _STORAGE_HOSTS
            or destination.port not in (None, 443)
            or destination.username is not None
            or destination.password is not None
        ):
            raise ValueError("Unexpected redirect from the pinned Hugging Face artifact")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_download(url: str) -> HTTPResponse:
    try:
        return cast(HTTPResponse, build_opener(_StorageRedirect()).open(url, timeout=30))
    except HTTPError as error:
        error.close()
        raise OSError(f"Hugging Face model request failed (HTTP {error.code})") from None
    except URLError:
        raise OSError("Pinned Hugging Face model is unavailable") from None


def _require_current_directory(directory: int, path: Path) -> None:
    with _directory(path) as live:
        if not os.path.samestat(os.fstat(live), os.fstat(directory)):
            raise ValueError(f"Radiance directory changed during preparation: {path}")


def _require_current_file(directory: int, path: Path, identity: tuple[int, ...]) -> None:
    _require_current_directory(directory, path.parent)
    if _identity(_file_info(directory, path)) != identity:
        raise ValueError(f"Radiance file changed during verification: {path}")


@contextmanager
def _staging_file(directory: int, prefix: str) -> Iterator[tuple[str, IO[bytes]]]:
    name = f".{prefix}-{uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(name, flags, mode=0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            yield name, stream
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


def _publish_receipt(
    directory: int, path: Path, model: RadianceModel, identity: tuple[int, ...], *, replace: bool
) -> None:
    content = json.dumps(
        {
            "schema_version": 1,
            "lock_sha256": model.lock_sha256,
            "model_identity": identity,
        },
        sort_keys=True,
    ).encode()
    if replace:
        replace_private_record(directory, path.name, content)
    else:
        with _staging_file(directory, "radiance-receipt") as (name, stream):
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            rename_without_replacement(directory, name, path.name)
            os.fsync(directory)


def prepare_model(
    recipe_directory: Path,
    models: Path,
    *,
    lock_sha256: str,
    approved_file: str | None,
    cancelled: Callable[[], bool] = lambda: False,
) -> None:
    """Verify local bytes or download one approved file, under the exclusive data guard."""
    model = load_model(recipe_directory, lock_sha256=lock_sha256)
    path = model.path(models)
    receipt = receipt_path(recipe_directory, models)
    if approved_file not in (None, model.relative_path.as_posix()):
        raise ValueError("The approved download is not the locked Radiance model file")
    download = model_requires_download(model, models)
    if download and approved_file is None:
        raise ValueError(f"Radiance model download was not approved: {path}")

    def check_cancel() -> None:
        if cancelled():
            raise InterruptedError("Cancelled Radiance model preparation")

    check_cancel()
    with ExitStack() as stack:
        receipts = stack.enter_context(_directory(receipt.parent, create=True))
        record = _read_receipt(receipts, receipt, model)
        directory = stack.enter_context(_directory(path.parent, create=download))
        if download:
            name, stream = stack.enter_context(_staging_file(directory, "radiance-download"))
            with _open_download(model.url) as source:
                _checksum(source.read1, model, stage=stream, check_cancel=check_cancel)
            stream.flush()
            os.fsync(stream.fileno())
            source_path = path.with_name(name)
        else:
            stream = stack.enter_context(_regular_file(directory, path))
            source_path = path
        identity = _local_identity(stream, model)
        if not download and (record is None or record.model_identity != identity):
            _checksum(stream.read, model, check_cancel=check_cancel)
        load_model(recipe_directory, lock_sha256=lock_sha256)
        _require_current_file(directory, source_path, identity)
        _require_current_directory(receipts, receipt.parent)
        if _read_receipt(receipts, receipt, model) != record:
            raise ValueError(f"Radiance preparation receipt changed during verification: {receipt}")
        # The commit publishes verified bytes before the receipt. If receipt publication fails,
        # the exact bytes remain available for an offline retry, never an unverified Start.
        check_cancel()
        if download:
            rename_without_replacement(directory, source_path.name, path.name)
            os.fsync(directory)
            published = _local_identity(stream, model)
            if published[:-1] != identity[:-1]:
                raise ValueError(f"Radiance file changed during publication: {path}")
            identity = published
            _require_current_file(directory, path, identity)
        if record is None or record.model_identity != identity:
            _publish_receipt(receipts, receipt, model, identity, replace=record is not None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--data-guard-fd", type=int, required=True)
    parser.add_argument("--lock-sha256", required=True)
    parser.add_argument("--approved-file")
    args = parser.parse_args(argv)
    stopped = False

    def cancel(_signal: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    previous = signal.signal(signal.SIGTERM, cancel)
    try:
        with data_guard(args.models, exclusive=True, inherited=args.data_guard_fd):
            prepare_model(
                args.recipe,
                args.models,
                lock_sha256=args.lock_sha256,
                approved_file=args.approved_file,
                cancelled=lambda: stopped,
            )
    except (OSError, HTTPException, ValueError) as error:
        print(f"Radiance model preparation failed: {error}", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    print("Verified the locked Radiance model", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
