#!/usr/bin/env python3
"""Download and verify the models for a bundled ComfyUI workflow."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

import paths
from lifecycle_locks import data_guard, require_data_root
from model_artifacts import artifact_path, source_bundle
from private_records import read_private_record, replace_private_record

RECIPE = Path(__file__).resolve().parents[1] / "recipes/comfyui"
LOCKS = RECIPE / "config/workflows"


@dataclass(frozen=True)
class Checkpoint:
    repository: str
    revision: str
    filename: str
    size_bytes: int
    sha256: str
    model_id: str

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"

    @property
    def comfyui_name(self) -> str:
        return self.filename if "/" in self.filename else f"checkpoints/{self.filename}"

    def path(self, data_root: Path) -> Path:
        return artifact_path(source_bundle(data_root, self.model_id), self.filename)


def parse_checkpoint(lock: object, path: Path, *, workflow: bool = False) -> Checkpoint:
    if not isinstance(lock, dict):
        raise ValueError(f"Expected a model object in {path}")
    source_bundle(Path(), lock.get("model_id"))
    filename = r"[\w.-]+\.safetensors"
    if workflow:
        filename = rf"(?:[\w-]+/)?{filename}"
    for key, pattern in (
        ("repository", r"[\w-][\w.-]*/[\w-][\w.-]*"),
        ("revision", r"[0-9a-f]{40}"),
        ("filename", filename),
        ("sha256", r"[0-9a-f]{64}"),
    ):
        if not isinstance(lock.get(key), str) or not re.fullmatch(pattern, lock[key], re.ASCII):
            raise ValueError(f"Invalid {key} in {path}")
    if type(lock.get("size_bytes")) is not int or lock["size_bytes"] <= 0:
        raise ValueError(f"Invalid size_bytes in {path}")
    return Checkpoint(**lock)


def _read_lock(path: Path, lock_sha256: str | None) -> object:
    lock = artifact_path(path.parent, path.name)
    descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"Model lock is not a regular file: {lock}")
        contents = stream.read()
    if lock_sha256 is not None and hashlib.sha256(contents).hexdigest() != lock_sha256:
        raise ValueError(f"Approved model lock changed: {lock}; preview preparation again")
    try:
        return json.loads(contents)
    except ValueError as error:
        raise ValueError(f"Invalid model lock {lock}: {error}") from error


def load_smoke_checkpoint(recipe: Path, *, lock_sha256: str | None = None) -> Checkpoint:
    lock = recipe / "config/models.lock.json"
    return parse_checkpoint(_read_lock(lock, lock_sha256), lock)


def load_workflow(path: Path, *, lock_sha256: str | None = None) -> list[Checkpoint]:
    entries = _read_lock(path, lock_sha256)
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Expected a nonempty model list in {path}")
    checkpoints = [parse_checkpoint(entry, path, workflow=True) for entry in entries]
    return list(_model_projection(checkpoints).values())


def _model_projection(checkpoints: Iterable[Checkpoint]) -> dict[str, Checkpoint]:
    projection: dict[str, Checkpoint] = {}
    for checkpoint in checkpoints:
        if projection.setdefault(checkpoint.comfyui_name, checkpoint) != checkpoint:
            raise ValueError(f"Conflicting ComfyUI model pins for {checkpoint.comfyui_name}")
    return projection


def serving_checkpoints(recipe: Path, *, smoke_only: bool) -> dict[str, Checkpoint]:
    checkpoints = [load_smoke_checkpoint(recipe)]
    if not smoke_only:
        for lock in sorted((recipe / "config/workflows").glob("*.lock.json")):
            checkpoints.extend(load_workflow(lock))
    return _model_projection(checkpoints)


type CheckpointIdentity = tuple[int, int, int, int, int]


def _identity(info: os.stat_result) -> CheckpointIdentity:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _checkpoint_identity(checkpoint: Checkpoint, path: Path) -> CheckpointIdentity:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != checkpoint.size_bytes:
        raise ValueError(f"Checkpoint type or size differs from the lock: {path}")
    return _identity(info)


def _checkpoint_digest(path: Path, identity: CheckpointIdentity) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if _identity(os.fstat(descriptor)) != identity:
            raise ValueError(f"Checkpoint changed during verification: {path}")
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        if _identity(os.fstat(descriptor)) != identity or _identity(path.lstat()) != identity:
            raise ValueError(f"Checkpoint changed during verification: {path}")
    return digest


_cached_checkpoint_digest = lru_cache(maxsize=64)(_checkpoint_digest)


def _require_checksum(checkpoint: Checkpoint, path: Path, digest: str) -> None:
    if digest != checkpoint.sha256:
        raise ValueError(f"Checkpoint checksum differs from the lock: {path}")


def verify_checkpoint(checkpoint: Checkpoint, path: Path, *, checksum: bool = True) -> None:
    identity = _checkpoint_identity(checkpoint, path)
    if checksum:
        _require_checksum(checkpoint, path, _checkpoint_digest(path, identity))


@contextmanager
def _verification_records(prefix: Path, *, create: bool) -> Iterator[int]:
    directory = artifact_path(prefix, "comfyui-verification")
    if create:
        paths.create_managed_directory(prefix)
        directory.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"Not a private ComfyUI verification directory: {directory}")
        yield descriptor
    finally:
        os.close(descriptor)


def _verification_record(
    checkpoint: Checkpoint, path: Path, identity: CheckpointIdentity
) -> tuple[str, bytes]:
    key = hashlib.sha256(os.fsencode(path)).hexdigest()
    return f"{key}.json", json.dumps([1, str(path), checkpoint.sha256, identity]).encode()


def _has_verification(
    checkpoint: Checkpoint, path: Path, identity: CheckpointIdentity, prefix: Path
) -> bool:
    name, expected = _verification_record(checkpoint, path, identity)
    try:
        with _verification_records(prefix, create=False) as directory:
            return read_private_record(directory, name, max_bytes=4096) == expected
    except OSError, ValueError:
        # Missing or invalid evidence never substitutes for hashing the asset.
        return False


def verify_checkpoint_for_use(checkpoint: Checkpoint, path: Path) -> None:
    """Use private preparation evidence only for the same locked bytes and unchanged inode."""
    identity = _checkpoint_identity(checkpoint, path)
    prefix = paths.runtime_prefix().expanduser().resolve()
    if not _has_verification(checkpoint, path, identity, prefix):
        _require_checksum(checkpoint, path, _cached_checkpoint_digest(path, identity))
    if _checkpoint_identity(checkpoint, path) != identity:
        raise ValueError(f"Checkpoint changed during verification: {path}")


class CheckpointVerificationUnconfirmed(ValueError):
    """Current checkpoint bytes cannot be confirmed from a local verification record."""


def require_checkpoint_verification_record(
    checkpoint: Checkpoint, path: Path, prefix: Path
) -> None:
    """Check existing private verification evidence without hashing or writing the checkpoint."""
    identity = _checkpoint_identity(checkpoint, path)
    if not _has_verification(checkpoint, path, identity, prefix):
        raise CheckpointVerificationUnconfirmed(
            f"No current checkpoint verification record: {path}"
        )
    if _checkpoint_identity(checkpoint, path) != identity:
        raise ValueError(f"Checkpoint changed during verification: {path}")


def _remember_verified_checkpoint(checkpoint: Checkpoint, path: Path, prefix: Path) -> None:
    identity = _checkpoint_identity(checkpoint, path)
    if _has_verification(checkpoint, path, identity, prefix):
        if _checkpoint_identity(checkpoint, path) != identity:
            raise ValueError(f"Checkpoint changed during verification: {path}")
        return
    _require_checksum(checkpoint, path, _checkpoint_digest(path, identity))
    name, expected = _verification_record(checkpoint, path, identity)
    try:
        with _verification_records(prefix, create=True) as directory:
            replace_private_record(directory, name, expected)
    except (OSError, ValueError) as error:
        print(
            f"Cannot record verification for {path}; launch will recheck it: {error}",
            file=sys.stderr,
        )


def download_remaining(checkpoint: Checkpoint, stage: Path, offset: int) -> None:
    request = Request(checkpoint.url)
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    with urlopen(request, timeout=60) as response:
        if response.status == 206:
            expected = f"bytes {offset}-{checkpoint.size_bytes - 1}/{checkpoint.size_bytes}"
            if response.headers.get("Content-Range") != expected:
                raise ValueError(f"Unexpected Content-Range for {checkpoint.filename}")
        elif response.status == 200:
            offset = 0  # The server may ignore Range and send the whole file.
        else:
            raise ValueError(f"Unexpected HTTP {response.status} for {checkpoint.filename}")
        with stage.open("ab" if offset else "wb") as output:
            while chunk := response.read(1024 * 1024):
                if output.tell() + len(chunk) > checkpoint.size_bytes:
                    raise ValueError(f"Download exceeds the locked size: {checkpoint.filename}")
                output.write(chunk)
            if output.tell() != checkpoint.size_bytes:
                raise ValueError(f"Incomplete download, rerun to resume: {checkpoint.filename}")


def prepare_checkpoint(
    checkpoint: Checkpoint,
    data_root: Path,
    *,
    allow_download: bool = True,
    verification_prefix: Path | None = None,
    data_identity: tuple[int, int] | None = None,
) -> None:
    """Resume a partial file and publish verified bytes without replacing existing models."""

    def check_root() -> None:
        if data_identity is not None:
            require_data_root(data_root, data_identity)

    check_root()
    path = checkpoint.path(data_root)
    prefix = verification_prefix or paths.runtime_prefix().expanduser().resolve()
    if allow_download:
        paths.create_managed_directory(path.parent)
    bundle = source_bundle(data_root, checkpoint.model_id)
    try:
        directory = os.open(bundle, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError as error:
        if allow_download:
            raise
        raise ValueError(f"Unapproved missing asset: {path}; preview preparation again") from error
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)

        def check_destination() -> None:
            check_root()
            if not os.path.samestat(bundle.lstat(), os.fstat(directory)):
                raise ValueError(f"Checkpoint destination changed: {bundle}")

        check_destination()
        path = checkpoint.path(data_root)
        try:
            _remember_verified_checkpoint(checkpoint, path, prefix)
        except FileNotFoundError as error:
            if not allow_download:
                raise ValueError(
                    f"Unapproved missing asset: {path}; preview preparation again"
                ) from error
        else:
            return
        stage = artifact_path(path.parent, f".{path.name}.{checkpoint.sha256}.part")
        try:
            info = stage.lstat()
        except FileNotFoundError:
            offset = 0
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Unsafe partial checkpoint: {stage}")
            offset = info.st_size
        if offset < checkpoint.size_bytes:
            download_remaining(checkpoint, stage, offset)
        try:
            verify_checkpoint(checkpoint, stage)
        except ValueError:
            check_destination()
            stage.unlink()
            raise
        check_destination()
        try:
            path.hardlink_to(stage)
        except FileExistsError:
            verify_checkpoint(checkpoint, path)
        stage.unlink()
        _remember_verified_checkpoint(checkpoint, path, prefix)
    finally:
        os.close(directory)


def main(argv: list[str] | None = None) -> int:
    from preparation_recovery import require_no_interrupted_jobs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", help="Workflow lock name from the selected recipe")
    parser.add_argument("--smoke", action="store_true", help="Prepare only the smoke checkpoint")
    parser.add_argument("--recipe", type=Path, help="Explicit selected recipe directory")
    parser.add_argument("--models", type=Path, default=paths.data_home(), help="Host data root")
    parser.add_argument("--data-guard-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--lock-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--approved-files", nargs="*", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.data_guard_fd is not None and (args.approved_files is None or args.lock_sha256 is None):
        parser.error("Managed asset preparation requires an approved lock digest and files")
    if (args.workflow is None) == (not args.smoke):
        parser.error("Select either a workflow or --smoke")
    recipe = args.recipe.expanduser().resolve() if args.recipe else RECIPE
    locks = recipe / "config/workflows" if args.recipe else LOCKS
    if args.workflow is not None:
        workflows = sorted(p.name.removesuffix(".lock.json") for p in locks.glob("*.lock.json"))
        if args.workflow not in workflows:
            parser.error(f"Unknown workflow {args.workflow!r}; choose from {', '.join(workflows)}")
    selection = "smoke" if args.smoke else args.workflow
    try:
        models = args.models.expanduser().resolve()
        if args.smoke:
            pins = [load_smoke_checkpoint(recipe, lock_sha256=args.lock_sha256)]
        else:
            pins = load_workflow(locks / f"{args.workflow}.lock.json", lock_sha256=args.lock_sha256)
        approved = set(args.approved_files) if args.approved_files is not None else None
        locked = {pin.path(models).relative_to(models).as_posix() for pin in pins}
        if approved is not None and approved - locked:
            raise ValueError(
                f"Approved files are not in the selected lock: {sorted(approved - locked)}"
            )
        inherited = args.data_guard_fd
        with data_guard(models, exclusive=inherited is not None, inherited=inherited):
            if inherited is None:
                require_no_interrupted_jobs(paths.runtime_prefix().expanduser().resolve(), models)
            for index, pin in enumerate(pins, 1):
                target = pin.path(models)
                action = "Verifying" if target.exists() else "Preparing"
                print(
                    f"[{index}/{len(pins)}] {action} {target} ({pin.size_bytes:,} bytes)",
                    flush=True,
                )
                prepare_checkpoint(
                    pin,
                    models,
                    allow_download=approved is None
                    or target.relative_to(models).as_posix() in approved,
                )
    except (OSError, HTTPException, ValueError, TypeError) as error:
        print(f"Model preparation failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified {len(pins)} model file(s) for {selection}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
