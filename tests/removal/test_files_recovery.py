"""Interruption and substitution at the physical removal boundaries."""

import hashlib
import os
import stat
from io import BufferedReader
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.removal import _files_linux, files


def _allow() -> None:
    pass


def _sealed(data: Path) -> Path:
    parent = data / "conversions"
    parent.mkdir(mode=0o700)
    path = parent / ("b" * 32)
    output = path / "output"
    output.mkdir(parents=True)
    (output / "file").write_bytes(b"published")
    (output / "file").chmod(0o400)
    output.chmod(0o500)
    path.chmod(0o500)
    return path


@pytest.mark.parametrize("step", ["chmod", "unlink", "rmdir"])
def test_remove_finishes_sealed_tree_after_durability_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    path = _sealed(tmp_path)
    proof = files.inspect(tmp_path, path).proof
    sync = os.fsync

    def interrupt(fd: int) -> None:
        (quarantine,) = path.parent.iterdir()
        output = quarantine / "output"
        if (
            (step == "chmod" and stat.S_IMODE(output.stat().st_mode) == 0o700)
            or (step == "unlink" and not (output / "file").exists())
            or (step == "rmdir" and not output.exists())
        ):
            raise OSError("Interrupted sync")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt)
        with pytest.raises(Problem) as error:
            files.remove(tmp_path, path, proof, _allow)

    assert error.value.reason == Reason.UNCERTAIN
    assert not path.exists()
    assert list(path.parent.iterdir())

    files.remove(tmp_path, path, proof, _allow, recover=True)

    assert not list(path.parent.iterdir())


def test_remove_keeps_published_tree_when_authority_expires_during_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _sealed(tmp_path)
    proof = files.inspect(tmp_path, path).proof
    digest = hashlib.file_digest
    expired = False

    def expire(stream: BufferedReader, algorithm: str) -> object:
        nonlocal expired
        expired = True
        return digest(stream, algorithm)

    def guard() -> None:
        if expired:
            raise Problem(Reason.CONFLICT, "Authority lost")

    with monkeypatch.context() as patch:
        patch.setattr(hashlib, "file_digest", expire)
        with pytest.raises(Problem) as error:
            files.remove(tmp_path, path, proof, guard)

    assert error.value.reason == Reason.CONFLICT
    assert files.inspect(tmp_path, path).proof == proof


def test_remove_refuses_to_read_replacement_during_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _sealed(tmp_path)
    proof = files.inspect(tmp_path, path).proof

    def stop_after_rename() -> None:
        if not path.exists():
            raise Problem(Reason.CONFLICT, "Authority lost")

    with pytest.raises(Problem):
        files.remove(tmp_path, path, proof, stop_after_rename)
    (quarantine,) = path.parent.iterdir()
    output = quarantine / "output"
    output.chmod(0o700)
    original = output / "file"
    original.rename(tmp_path / "original")
    original.write_bytes(b"foreign")
    original.chmod(0o400)

    def forbid_read(stream: BufferedReader, algorithm: str) -> None:
        pytest.fail("Read an unapproved replacement")

    monkeypatch.setattr(hashlib, "file_digest", forbid_read)
    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof, _allow, recover=True)

    assert error.value.reason == Reason.UNCERTAIN
    assert original.read_bytes() == b"foreign"


def test_inspect_refuses_same_device_mount_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _sealed(tmp_path)
    alias = (path / "output").stat()
    identity = _files_linux.identity

    def mount_alias(fd: int) -> tuple[int, int]:
        birth, mount = identity(fd)
        return birth, mount + int(os.path.samestat(alias, os.fstat(fd)))

    monkeypatch.setattr(_files_linux, "identity", mount_alias)
    with pytest.raises(Problem):
        files.inspect(tmp_path, path)


@pytest.mark.parametrize("recover", [True, False])
def test_remove_rejects_noncanonical_proof_before_dispatch(tmp_path: Path, recover: bool) -> None:
    path = _sealed(tmp_path)
    proof = files.inspect(tmp_path, path).proof

    with pytest.raises(Problem) as error:
        files.remove(tmp_path, path, proof + " ", _allow, recover=recover)

    assert error.value.reason == (Reason.UNCERTAIN if recover else Reason.CHANGED)
    assert files.inspect(tmp_path, path).proof == proof
