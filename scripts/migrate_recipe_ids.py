"""Preview or reverse a one-time rename of local Qwen recipe data on Linux."""

import argparse
import ctypes
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from launcher import local_selections
from paths import BASELINES_DIRNAME, RECIPES_SUBPATH, data_home, runtime_prefix
from recipe_ids import LEGACY_RECIPE_IDS

JOURNAL = ".recipe-id-migration-v1.json"
V1_RECIPE_IDS = {
    **LEGACY_RECIPE_IDS,
    "qwen3.8-27b-gguf-rx-9070-xt-16-gb-vram": "qwen3.8-27b-gguf",
}
CHECKOUT = Path(__file__).resolve().parents[1]


def overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def direct_path(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError(f"Expected an absolute path without symlinks or '..': {path}")


def directory_id(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Not a plain directory: {path}")
    return info.st_dev, info.st_ino


@contextmanager
def directory_fd(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def rename_directory(source: Path, target: Path) -> None:
    """Rename on the same filesystem; even an empty racing target must not be replaced."""
    with directory_fd(source.parent) as fd:
        libc = ctypes.CDLL(None, use_errno=True)
        if not hasattr(libc, "renameat2"):
            raise RuntimeError("This migration requires Linux renameat2 support")
        rename_noreplace = 1
        if libc.renameat2(
            fd, os.fsencode(source.name), fd, os.fsencode(target.name), rename_noreplace
        ):
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno), str(target))
        os.fsync(fd)


def docker(*args: str) -> str:
    return subprocess.run(
        ["sudo", "-n", "docker", *args], check=True, capture_output=True, text=True, timeout=15
    ).stdout


def check_containers(paths: list[Path]) -> None:
    """Reject affected recipe labels and running bind mounts (including the whole data root)."""
    names = set(V1_RECIPE_IDS) | set(V1_RECIPE_IDS.values())
    listing = docker("ps", "--format", '{{.ID}}|{{.Label "io.llm-recipes.recipe"}}')
    for row in listing.splitlines():
        container, sep, recipe = row.partition("|")
        if not sep or not re.fullmatch(r"[0-9a-f]{12,64}", container):
            raise ValueError("Unexpected Docker container listing")
        if recipe in names:
            raise ValueError(f"Stop container {container} serving {recipe}")
        try:
            mounts = json.loads(docker("inspect", "--format", "{{json .Mounts}}", container))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid mount listing for {container}") from error
        if not isinstance(mounts, list):
            raise ValueError(f"Cannot verify mounts for {container}")
        for mount in mounts:
            if not isinstance(mount, dict) or not isinstance(mount.get("Type"), str):
                raise ValueError(f"Cannot verify mount for {container}")
            if mount["Type"] == "bind":
                source = mount.get("Source")
                if not isinstance(source, str) or not Path(source).is_absolute():
                    raise ValueError(f"Cannot verify bind mount for {container}")
                if any(overlaps(Path(source).resolve(), path) for path in paths):
                    raise ValueError(f"Stop container {container} using {source}")


def read_journal(path: Path, allowed: set[str]) -> dict[str, list[int]] | None:
    direct_path(path)
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Not a migration journal: {path}")
    try:
        doc = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in migration journal: {path}") from error
    identity = directory_id(path.parent)
    if not isinstance(doc, dict) or identity is None or doc.get("root") != list(identity):
        raise ValueError(f"Journal does not identify this data root: {path}")
    entries = doc.get("moves")
    if not isinstance(entries, dict) or not entries or entries.keys() - allowed:
        raise ValueError(f"Invalid migration journal entries: {path}")
    for value in entries.values():
        if not isinstance(value, list) or len(value) != 2 or not all(type(n) is int for n in value):
            raise ValueError(f"Invalid directory identity in {path}")
    return entries


def write_journal(path: Path, entries: dict[str, list[int]], fd: int) -> None:
    # Persist every intent before the first rename. The inode's location is the progress marker.
    with NamedTemporaryFile(mode="w", dir=path.parent) as stream:
        json.dump({"root": directory_id(path.parent), "moves": entries}, stream)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)
        os.fsync(fd)


def check_trial_checkouts(home: Path) -> None:
    if not (CHECKOUT / ".git").exists():
        raise ValueError("Run the migration from the Git checkout that manages your runtime trials")
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=CHECKOUT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    for runtime in ("strata", "exllamav3-tabbyapi"):
        for record in (Path(common) / f"{runtime}-trials").glob("*.json"):
            try:
                state = json.loads(record.read_text())
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid runtime trial record: {record}") from error
            if not isinstance(state, dict) or not isinstance(state.get("models"), str):
                raise ValueError(f"Invalid runtime trial record: {record}")
            if state["models"] == str(home):
                candidate = state.get("candidate")
                if not isinstance(candidate, str) or not Path(candidate).is_absolute():
                    raise ValueError(f"Invalid runtime trial checkout: {record}")
                if os.path.lexists(candidate):
                    raise ValueError(f"Finish or discard the runtime trial in {candidate} first")


def migrate(home: Path, prefix: Path, *, apply: bool, rollback: bool) -> None:
    for path in (home, prefix):
        direct_path(path)
    if overlaps(home, prefix) or overlaps(home, CHECKOUT):
        raise ValueError("Data root must be separate from the runtime prefix and checkout")
    if any((parent / ".git").exists() for parent in (home, *home.parents)):
        raise ValueError(f"Refusing to rename data inside a Git checkout: {home}")
    pairs = {
        str(group / old): (home / group / old, home / group / new)
        for group in (RECIPES_SUBPATH, Path(BASELINES_DIRNAME))
        for old, new in V1_RECIPE_IDS.items()
    }
    if directory_id(home) is None:
        print(f"No data root at {home}; nothing to move.")
        return
    with ExitStack() as stack:
        fd = stack.enter_context(directory_fd(home))
        changing = apply or rollback
        if changing:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = home / JOURNAL
        recorded = read_journal(journal, set(pairs))
        if rollback and recorded is None:
            print("No journal; nothing to roll back.")
            return
        plan = []
        entries = {}
        for key, (old, new) in pairs.items():
            if old.name not in LEGACY_RECIPE_IDS and (recorded is None or key not in recorded):
                continue
            if rollback and recorded is not None and key not in recorded:
                continue
            direct_path(old.parent)
            before, after = directory_id(old), directory_id(new)
            if before and after:
                raise ValueError(f"Both directories exist; refusing to merge {old} and {new}")
            if recorded is not None:
                expected = recorded.get(key)
                if expected is None and before is None:
                    continue
                if expected is None or tuple(expected) != (before or after):
                    raise ValueError(f"Directory identity differs from the journal: {old} or {new}")
            elif before:
                entries[key] = list(before)
            if rollback and after:
                plan.append((new, old, after))
            elif not rollback and before:
                plan.append((old, new, before))
        if not plan:
            print("Nothing to move.")
            return
        if rollback:
            plan.reverse()
        for source, target, _ in plan:
            print(f"{source} -> {target}")
        lock = prefix / ".install.lock"
        if changing and prefix.exists():
            direct_path(lock)
            stream = stack.enter_context(lock.open("a"))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_trial_checkouts(home)
        for name in (*V1_RECIPE_IDS, *V1_RECIPE_IDS.values()):
            direct_path(prefix / "selections" / f"{name}.json")
            if local_selections(name, prefix=prefix):
                raise ValueError(f"Resolve the local runtime selection for {name} before migrating")
        if not changing:
            print("Preview only. Stop users of these paths before --apply; Docker not inspected.")
            return
        for source, _, _ in plan:
            if source.parent.name == str(RECIPES_SUBPATH):
                guard = source / ".prepare.lock"
                direct_path(guard)
                if guard.exists():
                    if not guard.is_file():
                        raise ValueError(f"Invalid preparation lock: {guard}")
                    handle = stack.enter_context(guard.open("rb"))
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_containers([path for source, target, _ in plan for path in (source, target)])
        if recorded is None:
            write_journal(journal, entries, fd)
        for source, target, expected_id in plan:
            if directory_id(source) != expected_id:
                raise ValueError(f"Directory changed during migration: {source}")
            rename_directory(source, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true", help="Perform the printed renames")
    modes.add_argument("--rollback", action="store_true", help="Reverse only journaled renames")
    args = parser.parse_args(argv)
    try:
        migrate(data_home(), runtime_prefix(), apply=args.apply, rollback=args.rollback)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Migration stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
