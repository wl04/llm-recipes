import errno
import fcntl
import hashlib
import os
import shutil
from pathlib import Path
from typing import Literal

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Progress, Receipt, Request, Workspace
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
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.jobs import Jobs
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


def admit(app: Launcher, staged: tuple[Path, str], key: str = "install") -> Receipt:
    ops = app.operations(spawn=lambda *_: None)
    request = Request("runtimes.install", str(staged[0]), (("digest", staged[1]),), True)
    receipt = ops.approve(ops.preview(request, app.observe(Workspace.RUNTIMES)), key)
    assert isinstance(receipt, Receipt)
    return receipt


@pytest.mark.parametrize("replacement", [False, True])
def test_materialize_does_not_recreate_or_write_moved_store_after_intent(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, replacement: bool
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    app.store.initialize()
    receipt = admit(app, staged)
    data = app.store.roots.data
    original = Jobs.begin

    def move(jobs: Jobs, job: str, owner: str, position: int) -> str | None:
        intent = original(jobs, job, owner, position)
        data.rename(tmp_path / "moved")
        if replacement:
            data.mkdir(mode=0o700)
        return intent

    monkeypatch.setattr(Jobs, "begin", move)
    with pytest.raises(Problem):
        app.run_worker(receipt.job_id, 1)

    assert data.exists() == replacement
    assert not (data / "bundles").exists()
    assert not (tmp_path / "moved" / "bundles").exists()


def test_materialize_preserves_foreign_tree_when_staging_directory_is_replaced(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "managed"
    bundles = LocalBundles(root, PLATFORM)
    moved = root / "moved"
    foreign: list[Path] = []
    sync = os.fsync

    def replace_stage(fd: int) -> None:
        sync(fd)
        if not foreign:
            for entry in root.glob(".bundle-*"):
                if os.path.samestat(entry.stat(), os.fstat(fd)):
                    entry.rename(moved)
                    entry.mkdir(mode=0o700)
                    (entry / "private").write_bytes(b"unchanged")
                    entry.chmod(0o500)
                    foreign.append(entry)

    monkeypatch.setattr(os, "fsync", replace_stage)
    with pytest.raises(Problem):
        bundles.materialize(*staged)

    (replacement,) = foreign
    assert (replacement / "private").read_bytes() == b"unchanged"
    assert replacement.stat().st_mode & 0o777 == 0o500
    assert not (root / staged[1]).exists()


@pytest.mark.parametrize("fault", ["contention", "full", "quota", "denied"])
def test_worker_releases_claims_after_confirmed_prepublication_failure(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    app.store.initialize()
    receipt = admit(app, staged)
    root = app.store.roots.data / "bundles"
    root.mkdir(mode=0o700)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)

    def full(*args: object, **kwargs: object) -> None:
        code = {"quota": errno.EDQUOT, "denied": errno.EACCES}.get(fault, errno.ENOSPC)
        raise OSError(code, "failed before rename")

    try:
        with monkeypatch.context() as patch:
            if fault == "contention":
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                patch.setattr(os, "rename", full)
            result = app.run_worker(receipt.job_id, 1)
    finally:
        os.close(fd)

    assert result.state == JobState.FAILED
    assert not (root / staged[1]).exists()
    assert admit(app, staged, "another").job_id != receipt.job_id


def test_reconcile_confirms_cancellation_when_rename_failed_before_acknowledgment(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "authority"
    app = launcher(None, True, authority=authority)
    app.store.initialize()
    receipt = admit(app, staged)
    original = Jobs.finish

    def cancel(jobs: Jobs, job: str, owner: str, intent: str, progress: Progress) -> Job:
        assert progress.state == "failed"
        jobs.cancel(job, jobs.inspect_job(job).revision)
        return original(jobs, job, owner, intent, progress)

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "failed before rename")

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", full)
        patch.setattr(Jobs, "finish", cancel)
        outcome = app.run_worker(receipt.job_id, 1)
    restarted = launcher(None, True, authority=authority)
    assert outcome.state == JobState.UNCERTAIN

    final = restarted.operations().reconcile(outcome.id, outcome.revision)

    assert final.state == JobState.CANCELLED
    assert not (app.store.roots.data / "bundles" / staged[1]).exists()
    assert admit(restarted, staged, "retry").job_id != receipt.job_id


def test_worker_keeps_claim_until_reconciled_when_cleanup_fails_after_publication(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "authority"
    app = launcher(None, True, authority=authority)
    catalog = Catalog(app.store, app.store.initialize())
    receipt = admit(app, staged)
    published = app.store.roots.data / "bundles" / staged[1]
    original = os.stat

    def fail_stage_stat(
        path: str, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        if str(path).startswith(".bundle-") and published.is_dir():
            raise OSError(errno.EIO, "failed to inspect staging after rename")
        return original(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", fail_stage_stat)
        outcome = app.run_worker(receipt.job_id, 1)

    assert published.is_dir()
    assert outcome.state == JobState.UNCERTAIN
    assert not catalog.list(Kind.RELEASE)
    with pytest.raises(Problem):
        admit(app, staged, "competing")
    restarted = launcher(None, True, authority=authority)
    final = restarted.operations().reconcile(outcome.id, outcome.revision)
    assert final.state == JobState.SUCCEEDED
    assert len(catalog.list(Kind.RELEASE)) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_reconcile_registers_published_bundle_when_catalog_reports_failure(
    tmp_path: Path, staged: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    catalog = Catalog(app.store, app.store.initialize())
    receipt = admit(app, staged)

    def fail(*args: object) -> None:
        if cancel:
            active = app.jobs.inspect_job(receipt.job_id)
            app.jobs.cancel(active.id, active.revision)
        raise Problem(Reason.FAILED, "Catalog write failed")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "publish", fail)
        outcome = app.run_worker(receipt.job_id, 1)
    assert outcome.state == JobState.UNCERTAIN

    final = app.operations().reconcile(outcome.id, outcome.revision)

    assert final.state == (JobState.CANCELLED if cancel else JobState.SUCCEEDED)
    assert len(catalog.list(Kind.RELEASE)) == 1
