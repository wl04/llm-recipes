"""Review and publish a single managed provider in an existing private Pi directory."""

import fcntl
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from llm_recipes.application.clients.pi import Change, Entry, provider_port
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.domain.json_input import document

_NAME = "models.json"
_LIMIT = 1 << 20
_CREATE = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY


def _models(raw: bytes | None) -> tuple[dict[str, object], dict[str, object]]:
    root = document(raw, limit=_LIMIT) if raw is not None else {}
    if "providers" not in root and root.keys() - {"$schema"}:
        raise Problem(Reason.INVALID, "Unrecognized Pi models file")
    providers = root.setdefault("providers", {})
    if (
        not isinstance(root.get("$schema", ""), str)
        or not isinstance(providers, dict)
        or not all(isinstance(value, dict) for value in providers.values())
    ):
        raise Problem(Reason.INVALID, "Invalid Pi provider configuration")
    return root, providers


def _fingerprint(providers: dict[str, object], key: str) -> str:
    return digest(providers[key]) if key in providers else ""


def _require_managed(provider: object, port: int, before: str) -> None:
    """An observed digest alone must not authorize edits to a custom provider."""
    models = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
        raise Problem(Reason.CONFLICT, "Not a managed Pi provider")
    model = models[0]
    expected = Entry(
        port,
        model.get("id", ""),
        model.get("contextWindow", 0),
        model.get("maxTokens"),
        model.get("input") == ["text", "image"],
    )
    if expected.fingerprint != before:
        raise Problem(Reason.CONFLICT, "Not a managed Pi provider")


def _patch(
    raw: bytes | None, revision: str, key: str, before: str, entry: Entry | None
) -> tuple[Change, bytes]:
    port = provider_port(key)
    if entry is not None and port != entry.port:
        raise Problem(Reason.INVALID, "Pi provider key does not match endpoint")
    root, providers = _models(raw)
    if _fingerprint(providers, key) != before:
        reason = Reason.CHANGED if before else Reason.CONFLICT
        raise Problem(reason, "Pi provider differs from the managed binding")
    if before:
        _require_managed(providers[key], port, before)
    if entry is None:
        if not before:
            raise Problem(Reason.MISSING, "No managed Pi provider to detach")
        del providers[key]
    else:
        providers[key] = entry.provider()
    after = _fingerprint(providers, key)
    if after == before and raw is not None:
        output = raw
    else:
        output = (json.dumps(root, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(output) > _LIMIT:
        raise Problem(Reason.INVALID, "Pi models file exceeds size limit")
    changes = hashlib.sha256(output).hexdigest()
    return Change(key, before, after, revision, changes), output


def _write_private(directory: int, name: str, content: bytes) -> None:
    fd = os.open(name, _CREATE, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(fd)
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise


class PiFile:
    def __init__(self, path: Path) -> None:
        self._path = path

    def _parent_identity(self, directory: int) -> tuple[int, int]:
        parent = self._path.parent
        info = os.fstat(directory)
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or parent.resolve(strict=True) != parent
            or not os.path.samestat(info, parent.lstat())
        ):
            raise Problem(Reason.DENIED, "Expected an owned private Pi directory")
        return info.st_dev, info.st_ino

    @contextmanager
    def _directory(self, *, lock: bool) -> Iterator[int]:
        if (
            self._path.anchor != "/"
            or self._path.name != _NAME
            or ".." in self._path.parts
            or not str(self._path).isprintable()
        ):
            raise Problem(Reason.INVALID, "Expected an absolute Pi models.json path")
        try:
            fd = os.open(self._path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            try:
                if lock:
                    self._parent_identity(fd)
                    # The directory inode survives atomic replacement of models.json.
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield fd
            finally:
                os.close(fd)
        except BlockingIOError:
            raise Problem(Reason.BLOCKED, "Pi configuration is busy") from None
        except FileNotFoundError:
            raise Problem(Reason.MISSING, "Pi configuration directory missing") from None
        except PermissionError:
            raise Problem(Reason.DENIED, "Pi configuration access denied") from None
        except OSError:
            raise Problem(Reason.UNAVAILABLE, "Cannot access Pi configuration") from None

    def _read(self, directory: int) -> tuple[bytes | None, str]:
        scope = self._parent_identity(directory)
        try:
            info = os.stat(_NAME, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None, digest((scope, None))
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or info.st_size > _LIMIT
        ):
            raise Problem(Reason.DENIED, "Unsafe or oversized Pi models file")
        fd = os.open(_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(fd)):
                raise Problem(Reason.CHANGED, "Pi models file replaced")
            raw = stream.read(_LIMIT + 1)
            try:
                current = os.stat(_NAME, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                raise Problem(Reason.CHANGED, "Pi models file removed during read") from None
            if (
                not os.path.samestat(info, current)
                or current.st_ctime_ns != info.st_ctime_ns
                or len(raw) != info.st_size
            ):
                raise Problem(Reason.CHANGED, "Pi models file changed during read")
        identity = (info.st_dev, info.st_ino, info.st_ctime_ns)
        return raw, digest((scope, identity, hashlib.sha256(raw).hexdigest()))

    def preview(self, key: str, before: str, entry: Entry | None) -> Change:
        """Bind a provider edit to the current file without creating directories or locks."""
        with self._directory(lock=False) as directory:
            raw, revision = self._read(directory)
            change, _ = _patch(raw, revision, key, before, entry)
            return change

    def _publish(self, directory: int, revision: str, raw: bytes | None, output: bytes) -> None:
        if self._read(directory)[1] != revision:
            raise Problem(Reason.CHANGED, "Pi configuration changed during reservation")
        base = f".{_NAME}.{secrets.token_hex(16)}"
        if raw is not None:
            _write_private(directory, base + ".bak", raw)
            os.fsync(directory)
        temporary = base + ".tmp"
        _write_private(directory, temporary, output)
        try:
            if self._read(directory)[1] != revision:
                raise Problem(Reason.CHANGED, "Pi configuration changed before publication")
            os.replace(temporary, _NAME, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(temporary, dir_fd=directory)
            raise
        os.fsync(directory)

    def apply(
        self,
        change: Change,
        entry: Entry | None,
        reserve: Callable[[], None],
        confirm: Callable[[str], None],
    ) -> None:
        """Keep the lock across durable intent, publication, verification and confirmation."""
        reserved = False
        try:
            with self._directory(lock=True) as directory:
                raw, revision = self._read(directory)
                if revision != change.revision:
                    raise Problem(Reason.CHANGED, "Pi configuration changed since review")
                reviewed, output = _patch(raw, revision, change.key, change.before, entry)
                if reviewed != change:
                    raise Problem(Reason.CHANGED, "Pi provider edit differs from review")
                reserve()
                reserved = True
                if raw != output:
                    self._publish(directory, revision, raw, output)
                observed, current = self._read(directory)
                if observed != output or (raw == output and current != revision):
                    raise Problem(Reason.CHANGED, "Pi configuration verification failed")
                _, providers = _models(observed)
                confirm(_fingerprint(providers, change.key))
        except Exception as exc:
            if reserved:
                raise Problem(Reason.UNCERTAIN, "Reconcile the pending Pi binding") from None
            if isinstance(exc, Problem):
                raise
            raise Problem(Reason.FAILED, "Pi reservation failed") from None

    def reconcile(self, key: str, confirm: Callable[[str], None]) -> None:
        """Report the current provider fingerprint under the publication lock."""
        provider_port(key)
        with self._directory(lock=True) as directory:
            raw, _ = self._read(directory)
            _, providers = _models(raw)
            try:
                os.fsync(directory)
                confirm(_fingerprint(providers, key))
            except Exception as exc:
                if isinstance(exc, Problem):
                    raise
                raise Problem(Reason.UNCERTAIN, "Pi binding not confirmed") from None
