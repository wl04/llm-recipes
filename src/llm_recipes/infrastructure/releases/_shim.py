"""Stable launcher bootstrap. Only the base interpreter and standard library are trusted here."""

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_MAX_ENTRIES = 32_768
_MAX_BYTES = 512 << 20


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def seal(destination: Path, expected: str) -> bytes:
    """Bind the nonrelocatable tree to this path, file identities and trusted manifest."""
    digest = hashlib.sha256(canonical((str(destination), expected)).encode())
    remaining = _MAX_BYTES
    entries = _MAX_ENTRIES

    def visit(path: Path, depth: int) -> None:
        nonlocal remaining, entries
        entries -= 1
        info = path.lstat()
        mode = info.st_mode
        if entries < 0 or depth > 64 or info.st_uid != os.getuid():
            raise ValueError("Invalid private release tree")
        relative = str(path.relative_to(destination))
        if stat.S_ISLNK(mode):
            if relative != "env/lib64" or os.readlink(path) != "lib":
                raise ValueError("Unexpected link in staged release")
        elif mode & 0o022 or (not depth and stat.S_IMODE(mode) != 0o700):
            raise ValueError("Unsafe permissions on staged release")
        # Creating the seal changes the root directory's timestamps.
        identity = (relative, info.st_dev, info.st_ino, mode, info.st_ctime_ns if depth else 0)
        digest.update(canonical(identity).encode())
        if stat.S_ISDIR(mode):
            children: list[str] = []
            with os.scandir(path) as directory_entries:
                for entry in directory_entries:
                    if not depth and entry.name == "seal":
                        continue
                    if len(children) >= entries:
                        raise ValueError("Too many staged files")
                    children.append(entry.name)
            for name in sorted(children):
                visit(path / name, depth + 1)
        elif stat.S_ISREG(mode):
            remaining -= info.st_size
            if info.st_nlink != 1 or remaining < 0:
                raise ValueError("Unsafe or oversized staged file")
            with os.fdopen(os.open(path, _READ), "rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        elif not stat.S_ISLNK(mode):
            raise ValueError("Unexpected staged file type")

    visit(destination, 0)
    return digest.hexdigest().encode()


def directory_id(path: Path) -> str:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
        or path.resolve(strict=True) != path
    ):
        raise ValueError("Unsafe launcher directory")
    return f"{info.st_dev}:{info.st_ino}"


def _file(path: Path, mode: int) -> tuple[os.stat_result, bytes]:
    with os.fdopen(os.open(path, _READ), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            info.st_uid != os.getuid()
            or info.st_mode != stat.S_IFREG | mode
            or info.st_nlink != 1
            or info.st_size > 65536
        ):
            raise ValueError("Unsafe launcher file")
        raw = stream.read(65537)
        if len(raw) != info.st_size:
            raise ValueError("Launcher file changed")
        return info, raw


def entry_id(path: Path) -> str:
    info, raw = _file(path, 0o700)
    return f"{info.st_dev}:{info.st_ino}:{hashlib.sha256(raw).hexdigest()}"


def proof(root: Path, digest: str) -> str:
    info, raw = _file(root / "seal", 0o600)
    if raw != seal(root, digest):
        raise ValueError("Release tree changed")
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:{raw.decode()}"


@dataclass(frozen=True)
class Selection:
    folder: str
    digest: str
    evidence: str

    def verify(self, authority: Path) -> Path:
        if not re.fullmatch("release-[a-f0-9]{32}", self.folder) or not re.fullmatch(
            "[a-f0-9]{64}", self.digest
        ):
            raise ValueError("Invalid release identity")
        root = authority / self.folder
        if proof(root, self.digest) != self.evidence:
            raise ValueError("Release seal changed")
        return root


@dataclass(frozen=True)
class Pointer:
    store: str
    directory: str
    parent: str
    script: str
    active: Selection
    previous: Selection | None

    @property
    def entry(self) -> Path:
        return Path(self.directory) / "llm-recipes"

    def check(self) -> None:
        if directory_id(self.entry.parent) != self.parent or entry_id(self.entry) != self.script:
            raise ValueError("Launcher entry changed")


def read(authority: Path) -> Pointer:
    _, raw = _file(authority / "activation.json", 0o600)
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid activation data") from exc
    previous = obj["previous"]
    pointer = Pointer(
        obj["store"],
        obj["directory"],
        obj["parent"],
        obj["script"],
        Selection(**obj["active"]),
        Selection(**previous) if previous is not None else None,
    )
    if canonical(asdict(pointer)).encode() != raw or not pointer.entry.is_absolute():
        raise ValueError("Invalid activation record")
    return pointer


def _management(args: list[str]) -> bool:
    while args:
        if args[0] == "--data":
            args = args[2:]
        elif args[0] in ("--json", "--offline") or args[0].startswith("--data="):
            args = args[1:]
        else:
            return args[0] == "launcher"
    return False


def invocation(python: str, authority: Path, *args: str) -> tuple[str, ...]:
    start = (
        "from pathlib import Path; from llm_recipes.cli import main; "
        f"raise SystemExit(main(authority=Path({str(authority)!r})))"
    )
    return python, "-I", "-B", "-c", start, *args


def launch(authority: Path, identity: str) -> None:
    try:
        fd = os.open(authority, _READ | os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if directory_id(authority) != identity or not os.path.samestat(
            os.fstat(fd), authority.lstat()
        ):
            raise ValueError("Authority changed")
        pointer = read(authority)
        pointer.check()
        if Path(__file__).absolute() != pointer.entry:
            raise ValueError("Unexpected launcher location")
        root = pointer.active.verify(authority)
        python = str(root / "env/bin/python")
        # Only management commands replace shared admission with the exclusive upgrade lock.
        os.set_inheritable(fd, not _management(sys.argv[1:]))
        os.execv(python, invocation(python, authority, *sys.argv[1:]))
    except OSError, ValueError, TypeError, KeyError, RecursionError:
        print("Launcher busy or unverifiable; inspect the installed release.", file=sys.stderr)
        raise SystemExit(3) from None
