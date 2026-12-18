import json
import os
import select
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts import reset_launcher

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reset-launcher.sh"
REPOSITORY = "https://github.com/wl04/llm-recipes.git"
COMMIT = "a" * 40
ROOTS = (
    ".config/llm-recipes",
    ".local/state/llm-recipes",
    ".local/share/llm-recipes",
    ".cache/llm-recipes",
    ".llm-recipes-authority",
)


def _run_reset(
    tmp_path: Path,
    confirmation: str,
    *args: str,
    origin: str = REPOSITORY,
    upstream: str = COMMIT,
    before_confirmation: Callable[[], None] | None = None,
    real_rm: bool = False,
    installed: bool = True,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    home = tmp_path / "home"
    for relative in ROOTS[:-1]:
        (home / relative).mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands"
    stub = bin_dir / "stub"
    stub.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "${0##*/}:$*" in
    'id:-u') echo 1000 ;;
    getent:*) printf 'test:x:1000:1000::%s:/bin/bash\\n' "$HOME" ;;
    'git:branch --show-current') echo main ;;
    'git:rev-parse --show-toplevel') pwd ;;
    'git:config --get remote.origin.url') echo "$TEST_ORIGIN" ;;
    'git:rev-parse HEAD') echo "$TEST_COMMIT" ;;
    'git:rev-parse refs/remotes/origin/main') echo "$TEST_UPSTREAM" ;;
    'uv:tool dir --bin') echo "$TEST_BIN" ;;
    'uv:tool list') printf '%s' "$TEST_INSTALLED" ;;
    'rm:-rf --one-file-system --preserve-root=all -- '*)
        target=${@: -1}
        [[ "$target" != */* ]]
        if [[ -n "$TEST_RM" ]]; then exec "$TEST_RM" "$@"; fi
        printf 'rm %s/%s\\n' "$PWD" "$target" >> "$TEST_LOG" ;;
    uv:*|rm:*) printf '%s %s\\n' "${0##*/}" "$*" >> "$TEST_LOG" ;;
    'llm-recipes:--version'|'llm-recipes:paths') ;;
    *) exit 1 ;;
esac
"""
    )
    stub.chmod(0o700)
    for name in ("id", "getent", "git", "uv", "rm", "llm-recipes"):
        (bin_dir / name).symlink_to(stub)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    command = ["bash", str(SCRIPT), *args]
    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TEST_ORIGIN": origin,
        "TEST_COMMIT": COMMIT,
        "TEST_UPSTREAM": upstream,
        "TEST_BIN": str(bin_dir),
        "TEST_LOG": str(log),
        "TEST_RM": (shutil.which("rm") or "") if real_rm else "",
        "TEST_INSTALLED": "llm-recipes v0.1.0\n" if installed else "",
    }
    with subprocess.Popen(
        command,
        cwd=checkout,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            if before_confirmation is not None:
                assert process.stdout is not None
                assert select.select([process.stdout], [], [], 5)[0], "Reset did not show its plan"
                assert process.stdout.readline().startswith("Install main")
                before_confirmation()
            stdout, stderr = process.communicate(confirmation + "\n", timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    return result, log.read_text().splitlines() if log.exists() else []


def _register_data(tmp_path: Path, data: Path) -> None:
    data.mkdir(parents=True)
    home = tmp_path / "home"
    authority = home / ".llm-recipes-authority"
    authority.mkdir(parents=True)
    database = home / ".local/state/llm-recipes/launcher.sqlite3"
    database.parent.mkdir(parents=True)
    database.touch()
    for directory in (authority, database.parent, data):
        directory.chmod(0o700)
    database.chmod(0o600)
    (authority / "registration.json").write_text(
        json.dumps(
            {
                "store": "test-store",
                "database": str(database),
                "data_path": str(data),
                **{
                    field: [info.st_dev, info.st_ino]
                    for field, info in (
                        ("file", database.stat()),
                        ("state", database.parent.stat()),
                        ("data", data.stat()),
                        ("authority", authority.stat()),
                    )
                },
            }
        )
    )


def test_reset_launcher_uninstalls_removes_and_installs_when_confirmed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _register_data(tmp_path, home / ".local/share/llm-recipes")

    result, commands = _run_reset(tmp_path, "DELETE")

    assert result.returncode == 0, result.stderr
    assert commands == [
        "uv tool uninstall llm-recipes",
        *(f"rm {home / path}" for path in ROOTS),
        f"uv tool install --python 3.14 git+{REPOSITORY}@{COMMIT}",
    ]


def test_reset_launcher_preserves_symlink_targets_when_purging_sealed_dirs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep"
    marker.touch()
    outside.chmod(0o555)
    bundle = home / ".local/share/llm-recipes/bundles/bundle"
    bundle.mkdir(parents=True)
    (bundle / "Dockerfile").touch(mode=0o444)
    (bundle / "link").symlink_to(outside, target_is_directory=True)
    bundle.chmod(0o555)
    conversion = home / ".local/share/llm-recipes/conversions/artifact"
    conversion.mkdir(parents=True)
    (conversion / "weights").touch(mode=0o400)
    conversion.chmod(0o500)

    try:
        result, commands = _run_reset(tmp_path, "DELETE", "--purge-only", real_rm=True)

        assert result.returncode == 0, result.stderr
        assert commands == ["uv tool uninstall llm-recipes"]
        assert all(not (home / path).exists() for path in ROOTS)
        assert marker.exists()
        assert outside.stat().st_mode & 0o777 == 0o555
    finally:
        for directory in (bundle, conversion, outside):
            if directory.exists():
                directory.chmod(0o700)


def test_reset_launcher_reinstalls_when_database_and_tool_are_missing(tmp_path: Path) -> None:
    custom = tmp_path / "model library"
    _register_data(tmp_path, custom)
    (tmp_path / "home/.local/state/llm-recipes/launcher.sqlite3").unlink()

    result, commands = _run_reset(tmp_path, "DELETE", str(custom), installed=False)

    assert result.returncode == 0, result.stderr
    assert "uv tool uninstall llm-recipes" not in commands
    assert f"rm {custom}" in commands
    assert commands[-1] == f"uv tool install --python 3.14 git+{REPOSITORY}@{COMMIT}"


def test_reset_launcher_accepts_explicit_custom_path_without_store_metadata(tmp_path: Path) -> None:
    custom = tmp_path / "model library"
    custom.mkdir()

    result, commands = _run_reset(tmp_path, "DELETE", "--purge-only", str(custom), installed=False)

    assert result.returncode == 0, result.stderr
    assert f"rm {custom}" in commands
    assert not any(command.startswith("uv ") for command in commands)


def test_reset_launcher_leaves_installation_intact_when_not_confirmed(tmp_path: Path) -> None:
    result, commands = _run_reset(tmp_path, "no")

    assert result.returncode != 0
    assert "No changes made" in result.stderr
    assert commands == []


def test_reset_launcher_requires_explicit_path_when_using_custom_data(tmp_path: Path) -> None:
    data = tmp_path / "model library"
    _register_data(tmp_path, data)

    result, commands = _run_reset(tmp_path, "DELETE")

    assert result.returncode != 0
    assert str(data) in result.stderr
    assert commands == []


def test_reset_launcher_includes_custom_data_when_exact_path_is_confirmed(tmp_path: Path) -> None:
    data = tmp_path / "model library"
    _register_data(tmp_path, data)

    result, commands = _run_reset(tmp_path, "DELETE", str(data))

    assert result.returncode == 0, result.stderr
    assert f"rm {data}" in commands


@pytest.mark.parametrize(
    ("origin", "upstream"),
    [("https://github.com/example/other.git", COMMIT), (REPOSITORY, "b" * 40)],
)
def test_reset_launcher_refuses_to_delete_when_checkout_is_not_upstream_main(
    tmp_path: Path, origin: str, upstream: str
) -> None:
    result, commands = _run_reset(tmp_path, "DELETE", origin=origin, upstream=upstream)

    assert result.returncode != 0
    assert "origin" in result.stderr
    assert commands == []


def test_reset_launcher_refuses_to_delete_through_symlink_when_cache_is_redirected(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    (home / ".cache/llm-recipes").symlink_to(home, target_is_directory=True)

    result, commands = _run_reset(tmp_path, "DELETE")

    assert result.returncode != 0
    assert "unsafe deletion target" in result.stderr
    assert commands == []


@pytest.mark.parametrize("replace_with_symlink", [True, False])
def test_reset_launcher_refuses_to_delete_when_ancestor_changes_after_preview(
    tmp_path: Path, replace_with_symlink: bool
) -> None:
    cache = tmp_path / "home/.cache"
    other = tmp_path / "other cache"
    (other / "llm-recipes").mkdir(parents=True)

    def replace_ancestor() -> None:
        previous = cache.with_name("previous cache")
        cache.rename(previous)
        if replace_with_symlink:
            cache.symlink_to(other, target_is_directory=True)
        else:
            cache.mkdir()
            (previous / "llm-recipes").rename(cache / "llm-recipes")

    result, commands = _run_reset(tmp_path, "DELETE", before_confirmation=replace_ancestor)

    assert result.returncode != 0
    expected = "unsafe deletion target" if replace_with_symlink else "target changed"
    assert expected in result.stderr
    assert commands == []


@pytest.mark.parametrize("record", ["null", "{}"])
def test_reset_launcher_clears_default_paths_when_registration_is_incomplete(
    tmp_path: Path, record: str
) -> None:
    authority = tmp_path / "home/.llm-recipes-authority"
    authority.mkdir(parents=True)
    (authority / "registration.json").write_text(record)

    result, commands = _run_reset(tmp_path, "DELETE", "--purge-only")

    assert result.returncode == 0, result.stderr
    assert "pass any custom paths explicitly" in result.stderr
    assert f"rm {authority}" in commands


@pytest.mark.parametrize("component", ["authority", "database"])
def test_reset_launcher_clears_default_paths_when_registration_is_missing(
    tmp_path: Path, component: str
) -> None:
    home = tmp_path / "home"
    if component == "authority":
        (home / ".llm-recipes-authority").mkdir(parents=True)
    else:
        database = home / ".local/state/llm-recipes/launcher.sqlite3"
        database.parent.mkdir(parents=True)
        database.touch()

    result, commands = _run_reset(tmp_path, "DELETE")

    assert result.returncode == 0, result.stderr
    assert f"rm {home / ROOTS[1]}" in commands


def _isolate_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    for kind in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.delenv(f"XDG_{kind}_HOME", raising=False)


def test_plan_refuses_deletion_when_mount_can_alias_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "checkout"
    mount = tmp_path / "alias"
    checkout.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (mount / "llm-recipes").mkdir(parents=True)
    _isolate_xdg(monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(mount))
    monkeypatch.setattr(reset_launcher, "_mounts", lambda: [Path("/"), mount])

    with pytest.raises(ValueError, match="alternate mount of a protected filesystem"):
        reset_launcher._plan(checkout, home, ())


def test_plan_refuses_to_delete_when_registration_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, home = tmp_path / "checkout", tmp_path / "home"
    checkout.mkdir()
    registration = home / ".llm-recipes-authority/registration.json"
    registration.parent.mkdir(parents=True)
    original = os.open

    def inaccessible(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if os.fsdecode(path) == str(registration):
            raise PermissionError("Cannot read the registration")
        return original(path, flags, mode, dir_fd=dir_fd)

    _isolate_xdg(monkeypatch)
    monkeypatch.setattr(os, "open", inaccessible)

    with pytest.raises(PermissionError, match="Cannot read the registration"):
        reset_launcher._plan(checkout, home, ())


def test_plan_refuses_bind_alias_when_mount_path_contains_nonbreaking_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, home = tmp_path / "active\u00a0checkout", tmp_path / "home"
    checkout.mkdir()
    (home / ".cache/llm-recipes").mkdir(parents=True)
    mountinfo = tmp_path / "mountinfo"
    mount_path = os.fsencode(checkout).replace(b" ", rb"\040")
    mountinfo.write_bytes(
        b"1 0 0:1 / / rw - tmpfs tmpfs rw\n"
        b"2 1 0:1 /source " + mount_path + b" rw - tmpfs tmpfs rw\n"
    )
    _isolate_xdg(monkeypatch)
    monkeypatch.setattr(reset_launcher, "_MOUNTINFO", mountinfo)

    with pytest.raises(ValueError, match="alternate mount of a protected filesystem"):
        reset_launcher._plan(checkout, home, ())


def test_erase_preserves_replacement_when_directory_changes_during_unsealing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "llm-recipes"
    target.mkdir()
    with reset_launcher._inspect_directory(target) as (snapshot, _):
        pass

    def replace_directory(path: Path, _parent: int, _expected: tuple[int, int]) -> None:
        path.rename(path.with_name("original"))
        path.mkdir()
        (path / "keep").touch()

    monkeypatch.setattr(reset_launcher, "_unseal_directories", replace_directory)

    with pytest.raises(ValueError, match="Deletion target changed"):
        reset_launcher._erase({target: snapshot})

    assert (target / "keep").exists()


def test_reset_launcher_refuses_purge_when_registered_state_is_elsewhere(tmp_path: Path) -> None:
    home = tmp_path / "home"
    authority = home / ".llm-recipes-authority"
    authority.mkdir(parents=True)
    database = tmp_path / "different-state/llm-recipes/launcher.sqlite3"
    (authority / "registration.json").write_text(
        json.dumps({"database": str(database), "data_path": str(home / ROOTS[2])})
    )

    result, commands = _run_reset(tmp_path, "DELETE", "--purge-only")

    assert result.returncode != 0
    assert "XDG_STATE_HOME" in result.stderr
    assert commands == []
