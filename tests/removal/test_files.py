"""Physical cleanup runs only against synthetic private stores."""

import json
import os
import stat
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.removal import files


def _allow() -> None:
    pass


def _file(path: Path, mode: int = 0o600) -> Path:
    path.write_bytes(b"inventory")
    path.chmod(mode)
    return path


def _target(data: Path, kind: str = "reports") -> Path:
    parent = data / kind
    parent.mkdir(mode=0o700)
    path = parent / ("a" * (64 if kind in ("blobs", "bundles") else 32))
    if kind == "blobs":
        return _file(path)
    path.mkdir(mode=0o700)
    if kind == "reports":
        _file(path / "a")
        _file(path / "b")
    else:
        directory, file = (0o500, 0o400) if kind == "conversions" else (0o555, 0o444)
        nested = path / "out"
        nested.mkdir()
        _file(nested / "file", file)
        nested.chmod(directory)
        path.chmod(directory)
    return path


@pytest.mark.parametrize(
    ("kind", "size", "mode"),
    [("reports", 18, 0o700), ("blobs", 9, 0o600), ("conversions", 9, 0o500), ("bundles", 9, 0o555)],
)
def test_remove_deletes_only_exact_inventory_after_read_only_inspect(
    tmp_path: Path, kind: str, size: int, mode: int
) -> None:
    path = _target(tmp_path, kind)
    sibling = _file(path.parent / "other")

    plan = files.inspect(tmp_path, path)

    assert plan.path == path
    assert plan.size == size
    assert plan.proof == canonical(json.loads(plan.proof))
    assert plan == files.inspect(tmp_path, path)
    assert stat.S_IMODE(path.stat().st_mode) == mode

    files.remove(tmp_path, path, plan.proof, _allow)
    files.remove(tmp_path, path, plan.proof, _allow, recover=True)

    assert list(path.parent.iterdir()) == [sibling]
    assert sibling.read_bytes() == b"inventory"


@pytest.mark.parametrize(
    "relative",
    [
        "blobs/123",
        "blobs/" + "a" * 32,
        "reports/" + "A" * 32,
        "external/" + "a" * 32,
        "reports/sub/" + "a" * 32,
        "bundles/" + "a" * 32,
        "conversions/" + "a" * 64,
    ],
)
def test_inspect_refuses_path_outside_native_layout(tmp_path: Path, relative: str) -> None:
    path = tmp_path / relative
    path.mkdir(parents=True, mode=0o700)

    with pytest.raises(Problem):
        files.inspect(tmp_path, path)


@pytest.mark.parametrize(
    "unsafe", ["root", "parent", "target", "hardlink", "symlink", "fifo", "mode"]
)
def test_inspect_refuses_unsafe_physical_object(tmp_path: Path, unsafe: str) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    path = _target(data)
    if unsafe in ("root", "parent", "target"):
        replaced = {"root": data, "parent": path.parent, "target": path}[unsafe]
        replaced.rename(tmp_path / "moved")
        replaced.symlink_to(tmp_path / "moved")
    elif unsafe == "hardlink":
        os.link(path / "a", tmp_path / "external")
    elif unsafe == "symlink":
        (path / "third").symlink_to(path / "a")
    elif unsafe == "fifo":
        os.mkfifo(path / "fifo")
    else:
        path.parent.chmod(0o755)

    with pytest.raises(Problem):
        files.inspect(data, path)


def test_inspect_refuses_oversized_step_inventory(tmp_path: Path) -> None:
    path = _target(tmp_path)
    for index in range(2100):
        _file(path / (str(index) + "x" * 150))

    with pytest.raises(Problem):
        files.inspect(tmp_path, path)


@pytest.mark.parametrize("change", ["hidden", "content", "identity", "alias", "parent", "root"])
def test_remove_refuses_substitution_during_guard(tmp_path: Path, change: str) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    path = _target(data)
    proof = files.inspect(data, path).proof

    def change_target() -> None:
        if change == "hidden":
            _file(path / ".extra")
        elif change == "content":
            (path / "b").write_bytes(b"different")
        elif change == "identity":
            _file(tmp_path / "copy").replace(path / "b")
        elif change == "alias":
            os.link(path / "b", tmp_path / "alias")
        else:
            replaced = path.parent if change == "parent" else data
            replaced.rename(tmp_path / "old")
            replaced.mkdir(mode=0o700)
            if change == "parent":
                (tmp_path / "old" / path.name).rename(path)
            else:
                (tmp_path / "old/reports").rename(path.parent)

    with pytest.raises(Problem):
        files.remove(data, path, proof, change_target)

    assert (path / "a").exists()
    assert (path / "b").exists()


def test_remove_preserves_original_when_guard_denies_dispatch(tmp_path: Path) -> None:
    path = _target(tmp_path)
    proof = files.inspect(tmp_path, path).proof

    def deny() -> None:
        raise Problem(Reason.CONFLICT, "Lost authority")

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, deny)

    assert error.value.reason == Reason.CONFLICT
    assert files.inspect(tmp_path, path).proof == proof


def test_remove_reports_not_dispatched_when_recovery_finds_intact_original(tmp_path: Path) -> None:
    path = _target(tmp_path)
    proof = files.inspect(tmp_path, path).proof

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, _allow, recover=True)

    assert error.value.reason == Reason.FAILED
    assert files.inspect(tmp_path, path).proof == proof


def _interrupt(data: Path, path: Path, proof: str, *, partial: bool = False) -> Path:
    def lose_authority() -> None:
        if not path.exists() and (not partial or not any(path.parent.glob("*/a"))):
            raise Problem(Reason.CONFLICT, "Lost authority")

    with pytest.raises(Problem) as error:
        files.remove(data, path, proof, lose_authority)
    assert error.value.reason == Reason.UNCERTAIN
    assert not path.exists()
    (quarantine,) = path.parent.iterdir()
    return quarantine


@pytest.mark.parametrize("partial", [False, True])
def test_remove_finishes_exact_quarantine_after_interruption(tmp_path: Path, partial: bool) -> None:
    path = _target(tmp_path)
    proof = files.inspect(tmp_path, path).proof
    quarantine = _interrupt(tmp_path, path, proof, partial=partial)
    assert (quarantine / "a").exists() is not partial
    assert (quarantine / "b").exists()

    files.remove(tmp_path, path, proof, _allow, recover=True)

    assert not list(path.parent.iterdir())


@pytest.mark.parametrize(
    "change", ["original", "quarantine", "add", "replace", "hardlink", "content"]
)
def test_remove_preserves_suspicious_quarantine_on_recovery(tmp_path: Path, change: str) -> None:
    path = _target(tmp_path)
    proof = files.inspect(tmp_path, path).proof
    quarantine = _interrupt(tmp_path, path, proof, partial=True)
    remaining = quarantine / "b"
    if change == "original":
        path.mkdir(mode=0o700)
    elif change == "quarantine":
        quarantine.rename(tmp_path / "moved")
        quarantine.mkdir(mode=0o700)
        (tmp_path / "moved/b").rename(remaining)
    elif change == "add":
        _file(quarantine / ".extra")
    elif change == "replace":
        _file(tmp_path / "new").replace(remaining)
    elif change == "hardlink":
        os.link(remaining, tmp_path / "alias")
    else:
        remaining.write_bytes(b"different")

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, _allow, recover=True)

    assert error.value.reason == Reason.UNCERTAIN
    assert remaining.exists()


def test_remove_preserves_replacement_appearing_after_rename(tmp_path: Path) -> None:
    path = _target(tmp_path)
    proof = files.inspect(tmp_path, path).proof

    def replace() -> None:
        if not path.exists():
            _file(path)

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, replace)

    assert error.value.reason == Reason.UNCERTAIN
    assert path.read_bytes() == b"inventory"
    assert len(list(path.parent.glob("*/a"))) == 1
