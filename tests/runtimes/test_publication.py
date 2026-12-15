import errno
import fcntl
import hashlib
import os
import shutil
from pathlib import Path
from typing import Literal

import pytest

from llm_recipes.application.runtimes.acquisition import (
    Facts,
    Image,
    Runtime,
    Scope,
    Strategy,
    execute,
    preview,
)
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.images.bundles import LocalBundles

PLATFORM = "linux/amd64"


@pytest.fixture
def staged(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "source"
    source.mkdir()
    files = []
    for role, name, content in (
        ("build", "Dockerfile", b"FROM scratch"),
        ("helper", "serve/entry.py", b"pass"),
    ):
        path = source / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o644)
        files.append(
            {
                "path": name,
                "role": role,
                "mode": 0o644,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    raw = canonical(
        {
            "schema": 1,
            "interface": 1,
            "family": "strata",
            "release": "v1",
            "platform": PLATFORM,
            "architecture": "gfx1100",
            "features": [],
            "compatibility": "v1",
            "files": files,
            "bases": [],
        }
    ).encode()
    manifest = source / "manifest.json"
    manifest.write_bytes(raw)
    manifest.chmod(0o644)
    return source, hashlib.sha256(raw).hexdigest()


def test_materialize_refuses_busy_publication_when_another_writer_holds_root(
    tmp_path: Path, staged: tuple[Path, str]
) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    bundles = LocalBundles(root, PLATFORM)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with pytest.raises(Problem) as error:
            bundles.materialize(*staged)

        assert error.value.reason == Reason.CONFLICT
        assert not list(root.iterdir())
    finally:
        os.close(fd)
    assert bundles.materialize(*staged) == bundles.verify(staged[1])


def test_materialize_discards_sealed_stage_when_publication_fails_before_rename(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "managed"
    bundles = LocalBundles(root, PLATFORM)

    def full(*_args: object, **_options: object) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", full)
        with pytest.raises(Problem) as error:
            bundles.materialize(*staged)

    assert error.value.reason == Reason.UNAVAILABLE
    assert not list(root.iterdir())
    assert bundles.materialize(*staged) == bundles.verify(staged[1])


def test_materialize_requests_reconciliation_when_publication_durability_is_unknown(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "managed"
    bundles = LocalBundles(root, PLATFORM)
    sync = os.fsync

    def fail_root_sync(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), root.stat()):
            raise OSError(errno.EIO, "failed to sync directory")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_root_sync)
        with pytest.raises(Problem) as error:
            bundles.materialize(*staged)

    assert error.value.reason == Reason.UNCERTAIN
    assert error.value.resource == staged[1]
    assert error.value.remedy
    assert bundles.verify(staged[1]).source == root / staged[1]


class Builder:
    scope = Scope("unix:///var/run/docker.sock", "cpu-fixture", "direct")

    def __init__(self, installed: Bundle) -> None:
        self.installed = installed
        self.receipt: Image | None = None

    def snapshot(self, bundle: Bundle) -> Facts:
        assert bundle == self.installed
        return Facts(self.scope, (), None)

    def pull(self, scope: Scope, reference: str, platform: str) -> str:
        raise AssertionError((scope, reference, platform))

    def inspect(self, scope: Scope, image_id: str) -> Image:
        assert scope == self.scope
        assert self.receipt is not None
        assert image_id == self.receipt.id
        return self.receipt

    def build(
        self,
        scope: Scope,
        bundle: Bundle,
        bases: tuple[Image, ...],
        *,
        network: Literal["none"],
        pull: Literal[False],
    ) -> str:
        assert scope == self.scope
        assert bundle == self.installed
        assert bases == ()
        assert network == "none"
        assert not pull
        assert (bundle.source / "Dockerfile").read_bytes() == b"FROM scratch"
        assert (bundle.source / "serve/entry.py").read_bytes() == b"pass"
        self.receipt = Image(
            scope.daemon, "sha256:" + "c" * 64, PLATFORM, None, Runtime.from_bundle(bundle)
        )
        return self.receipt.id


@pytest.mark.parametrize("tamper", [False, True])
def test_execute_uses_only_verified_publication_when_staging_source_has_been_removed(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, tamper: bool
) -> None:
    source, expected = staged
    bundles = LocalBundles(tmp_path / "managed", PLATFORM)
    bundle = bundles.materialize(source, expected)
    builder = Builder(bundle)
    review = preview("store", bundle, Strategy.BUILD, True, builder.snapshot(bundle))
    shutil.rmtree(source)
    monkeypatch.chdir(tmp_path)
    if tamper:
        helper = bundles.path(expected, "serve/entry.py")
        helper.chmod(0o644)
        helper.write_bytes(b"oops")
        helper.chmod(0o444)

        with pytest.raises(Problem) as error:
            execute("store", expected, Strategy.BUILD, True, review.digest, bundles, builder)

        assert error.value.reason == Reason.CHANGED
        assert builder.receipt is None
    else:
        receipt = execute("store", expected, Strategy.BUILD, True, review.digest, bundles, builder)

        assert receipt == builder.receipt
