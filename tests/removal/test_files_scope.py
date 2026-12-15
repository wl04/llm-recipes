"""No traversal outside native scope or replacement of quarantine names."""

import hashlib
import os
from io import BufferedReader
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.removal import _files_linux, files


def _blob(tmp_path: Path) -> Path:
    parent = tmp_path / "blobs"
    parent.mkdir(mode=0o700)
    return parent / ("c" * 64)


def test_inspect_refuses_descent_when_blob_is_a_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _blob(tmp_path)
    path.mkdir(mode=0o700)
    (path / "other").write_bytes(b"unmanaged")

    def forbid_read(stream: BufferedReader, algorithm: str) -> None:
        pytest.fail("Read below a non-file blob")

    monkeypatch.setattr(hashlib, "file_digest", forbid_read)
    with pytest.raises(Problem):
        files.inspect(tmp_path, path)


def test_remove_preserves_both_files_when_quarantine_is_claimed_during_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _blob(tmp_path)
    path.write_bytes(b"approved")
    path.chmod(0o600)
    proof = files.inspect(tmp_path, path).proof
    rename = _files_linux.quarantine

    def collide(parent: int, name: str, destination: str) -> None:
        (path.parent / destination).write_bytes(b"foreign")
        rename(parent, name, destination)

    monkeypatch.setattr(_files_linux, "quarantine", collide)
    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, lambda: None)

    assert error.value.reason == Reason.UNCERTAIN
    assert path.read_bytes() == b"approved"
    assert {p.read_bytes() for p in path.parent.iterdir()} == {b"approved", b"foreign"}


def test_remove_preserves_recreated_blob_with_same_bytes_and_modification_time(
    tmp_path: Path,
) -> None:
    path = _blob(tmp_path)
    path.write_bytes(b"approved")
    path.chmod(0o600)
    proof = files.inspect(tmp_path, path).proof

    def stop() -> None:
        if not path.exists():
            raise Problem(Reason.CONFLICT, "Authority lost")

    with pytest.raises(Problem):
        files.remove(tmp_path, path, proof, stop)
    (quarantine,) = path.parent.iterdir()
    original = quarantine.stat()
    quarantine.rename(tmp_path / "moved")
    quarantine.write_bytes(b"approved")
    quarantine.chmod(0o600)
    os.utime(quarantine, ns=(original.st_atime_ns, original.st_mtime_ns))

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, lambda: None, recover=True)

    assert error.value.reason == Reason.UNCERTAIN
    assert quarantine.read_bytes() == b"approved"
