"""Bounded local reads and exact inventories of the private installation."""

import os
import stat
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason, digest


def _unsafe() -> Problem:
    return Problem(Reason.DENIED, "Unsafe BetterBench path, ownership or permissions")


def absolute(value: str) -> Path:
    path = Path(value)
    if (
        path.anchor != "/"
        or ".." in path.parts
        or str(path) != value
        or not value.isprintable()
        or len(value.encode()) > 4096
    ):
        raise Problem(Reason.INVALID, "Use a canonical absolute local path")
    return path


def _directory_info(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid not in (0, os.getuid())
        or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
    ):
        raise _unsafe()
    return info


def directory(path: Path, *, private: bool = False) -> os.stat_result:
    absolute(str(path))
    for parent in reversed(path.parents):
        _directory_info(parent)
    info = _directory_info(path)
    if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
        raise _unsafe()
    return info


def read(path: Path, limit: int, *, interpreter: bool = False, staged: bool = False) -> bytes:
    # uv may honor a group-writable umask inside our private temporary directory.
    if staged and path.resolve(strict=True) != path:
        raise _unsafe()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > limit
            or info.st_mode & (0o6000 if staged else 0o6022)
            or (not interpreter and (info.st_uid != os.getuid() or info.st_nlink != 1))
            or (interpreter and (info.st_uid not in (0, os.getuid()) or not info.st_mode & 0o100))
        ):
            raise _unsafe()
        with os.fdopen(fd, "rb", closefd=False) as stream:
            body = stream.read(limit + 1)
        after = path.lstat()
        if (
            len(body) != info.st_size
            or not os.path.samestat(info, after)
            or info.st_ctime_ns != after.st_ctime_ns
        ):
            raise Problem(Reason.CHANGED, "BetterBench input changed while reading")
        return body
    finally:
        os.close(fd)


def create(root: Path, name: str, body: bytes) -> None:
    path = root / name
    mode = 0o700 if name == "env/bin/python" else 0o600
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(fd)


def inventory(root: Path, expected: dict[str, bytes]) -> str:
    """Reject unknown entries, including imports, activation hooks and executable aliases."""
    base = directory(root, private=True)
    parents = {str(parent) for name in expected for parent in Path(name).parents}
    seen: dict[str, tuple[int, int]] = {}

    def visit(folder: Path) -> None:
        with os.scandir(folder) as entries:
            for entry in entries:
                path = Path(entry.path)
                name = str(path.relative_to(root))
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != base.st_dev or info.st_uid != base.st_uid:
                    raise _unsafe()
                if name in parents:
                    if info.st_mode != stat.S_IFDIR | 0o700:
                        raise _unsafe()
                    visit(path)
                elif name in expected:
                    mode = 0o700 if name == "env/bin/python" else 0o600
                    if info.st_mode != stat.S_IFREG | mode:
                        raise _unsafe()
                    body = expected[name]
                    if read(path, len(body)) != body:
                        raise Problem(Reason.CHANGED, "BetterBench file bytes changed")
                else:
                    raise Problem(Reason.CHANGED, "Unexpected file in BetterBench installation")
                seen[name] = (info.st_ino, info.st_ctime_ns)

    visit(root)
    if not expected.keys() <= seen.keys():
        raise Problem(Reason.CHANGED, "Incomplete BetterBench installation")
    seen.pop("receipt.json", None)
    return digest((base.st_dev, base.st_ino, seen))
