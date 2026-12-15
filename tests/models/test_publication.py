import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from tests.models.fixtures import gguf
from tests.models.test_downloads import URL, Transfer


def source_for(tmp_path: Path, transfer: Transfer) -> tuple[Path, PinnedFile]:
    transfer.body = gguf("tiny")
    pin = PinnedFile("w.gguf", URL, len(transfer.body), hashlib.sha256(transfer.body).hexdigest())
    path = tmp_path / "pin.json"
    path.write_text(canonical({"schema": 1, "files": [asdict(pin)]}))
    return path, pin


def submit(app: Launcher, path: Path, submission: str) -> Receipt:
    ops = app.operations(spawn=lambda *_: None)
    review = ops.preview(Request("models.acquire", str(path)), app.observe(Workspace.MODELS))
    receipt = ops.approve(review, submission)
    assert isinstance(receipt, Receipt)
    return receipt


def test_acquire_retains_pinned_identity_and_reuses_one_owned_artifact_offline(
    tmp_path: Path,
) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    authority = tmp_path / "authority"
    app = launcher(None, False, authority=authority, fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    first = submit(app, path, "first")

    job = app.run_worker(first.job_id, 1)
    assert job.state == JobState.SUCCEEDED
    offline = launcher(None, True, authority=authority, fetch=transfer)
    another = submit(offline, path, "repeat")
    assert offline.run_worker(another.job_id, 1).state == JobState.SUCCEEDED

    assert transfer.offsets == [0]
    (model,) = catalog.list(Kind.MODEL)
    (variant,) = catalog.list(Kind.VARIANT)
    (artifact,) = catalog.list(Kind.ARTIFACT)
    assert artifact.ownership
    assert json.loads(artifact.ownership)["sha256"] == pin.sha256
    assert json.loads(artifact.ownership)["store"] == catalog.identity
    assert pin.url in model.payload
    profiles = tuple(
        Resource(p, Kind.PROFILE, p, "{}", (("main", variant.id),)) for p in ("a", "b")
    )
    catalog.publish(profiles)
    assert set(catalog.consumers(variant.id)) == {model, *profiles}
    path.unlink()
    assert offline.diagnose("model", model.id)[0].reason is None
    blob = app.store.roots.data / "blobs" / pin.sha256
    blob.write_bytes(b"corrupt")
    assert offline.diagnose("model", model.id)[0].reason == Reason.CHANGED


def test_acquire_does_not_claim_ownership_of_equivalent_preexisting_file(tmp_path: Path) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    app = launcher(None, True, authority=tmp_path / "authority", fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    directory = app.store.roots.data / "blobs"
    directory.mkdir(mode=0o700)
    (directory / pin.sha256).write_bytes(transfer.body)
    (directory / pin.sha256).chmod(0o600)
    receipt = submit(app, path, "reuse")

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    assert not transfer.offsets
    assert catalog.list(Kind.ARTIFACT)[0].ownership is None


@pytest.mark.parametrize("changed", [False, True])
def test_reconcile_requires_the_original_inode_after_publication_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    app = launcher(None, False, authority=tmp_path / "authority", fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    receipt = submit(app, path, "crash")
    original = os.unlink

    def interrupt(name: str, *, dir_fd: int) -> None:
        if name == pin.sha256 + ".part":
            raise OSError("interrupted before unlink")
        original(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        crashed = app.run_worker(receipt.job_id, 1)
    assert crashed.state == JobState.UNCERTAIN
    blob = app.store.roots.data / "blobs" / pin.sha256
    partial = blob.with_suffix(".part")
    assert blob.samefile(partial)
    if changed:
        new = tmp_path / "replacement"
        new.write_bytes(transfer.body)
        new.chmod(0o600)
        new.replace(blob)

    result = app.operations().reconcile(crashed.id, crashed.revision)

    if changed:
        assert result.state == JobState.UNCERTAIN
        assert partial.exists()
        assert not catalog.list(Kind.ARTIFACT)
        with pytest.raises(Problem):
            submit(app, path, "conflict")
    else:
        assert result.state == JobState.BLOCKED
        assert result.progress[0].state == "succeeded"
        assert not partial.exists()
        assert catalog.list(Kind.ARTIFACT)[0].ownership
        assert not catalog.list(Kind.MODEL)
        app.operations().cancel(result.id, result.revision)
        another = submit(app, path, "complete")
        assert app.run_worker(another.job_id, 1).state == JobState.SUCCEEDED
    assert transfer.offsets == [0]


def test_acquire_refuses_aliased_destinations_before_transfer(tmp_path: Path) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    path.write_text(canonical({"schema": 1, "files": [asdict(pin), dict(asdict(pin), name="x")]}))
    app = launcher(None, False, authority=tmp_path / "authority", fetch=transfer)
    app.store.initialize()

    with pytest.raises(Problem) as problem:
        submit(app, path, "alias")

    assert problem.value.reason == Reason.INVALID
    assert not app.jobs.recent()
    assert not transfer.offsets
