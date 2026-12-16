import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Job, JobState, Progress, Receipt, Request, Workspace
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.jobs import Jobs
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


@pytest.mark.parametrize("directory_scan", [False, True])
def test_add_rejects_managed_partial_when_interrupted_prefix_is_valid_gguf(
    tmp_path: Path, directory_scan: bool
) -> None:
    transfer = Transfer()
    transfer.body = gguf("tiny")
    complete = transfer.body + bytes(16)
    pin = PinnedFile("w.gguf", URL, len(complete), hashlib.sha256(complete).hexdigest())
    manifest = tmp_path / "pin.json"
    manifest.write_text(canonical({"schema": 1, "files": [asdict(pin)]}))
    app = launcher(None, False, authority=tmp_path / "authority", fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    first = submit(app, manifest, "interrupted")
    assert app.run_worker(first.job_id, 1).state == JobState.FAILED
    partial = app.store.roots.data / "blobs" / (pin.sha256 + ".part")
    assert partial.read_bytes() == transfer.body
    source = partial.parent if directory_scan else partial
    ops = app.operations(spawn=lambda *_: None)

    with pytest.raises(Problem) as error:
        ops.preview(Request("models.add", str(source)), app.observe(Workspace.MODELS))

    assert error.value.reason == Reason.BLOCKED
    assert not catalog.list(Kind.ARTIFACT)
    transfer.body = complete
    resumed = submit(app, manifest, "resume")
    assert app.run_worker(resumed.job_id, 1).state == JobState.SUCCEEDED
    assert transfer.offsets == [0, len(complete) - 16]
    assert not partial.exists()
    assert catalog.list(Kind.ARTIFACT)[0].ownership


@pytest.mark.parametrize("matching", [True, False])
def test_acquire_keeps_registered_external_partial_unmodified(
    tmp_path: Path, matching: bool
) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    app = launcher(None, False, authority=tmp_path / "authority", fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    directory = app.store.roots.data / "blobs"
    directory.mkdir(mode=0o700)
    foreign = directory / (pin.sha256 + ".part")
    content = transfer.body if matching else gguf("same")
    assert len(content) == pin.size
    foreign.write_bytes(content)
    foreign.chmod(0o600)
    ops = app.operations(spawn=lambda *_: None)
    review = ops.preview(Request("models.add", str(foreign)), app.observe(Workspace.MODELS))
    job = app.jobs.admit(review, "external")
    assert app.run_worker(job.job_id, 1).state == JobState.SUCCEEDED

    receipt = submit(app, path, "download")
    result = app.run_worker(receipt.job_id, 1)

    assert result.state != JobState.SUCCEEDED
    assert foreign.read_bytes() == content
    assert not transfer.offsets
    (record,) = catalog.list(Kind.ARTIFACT)
    assert record.ownership is None


def test_reconcile_confirms_download_when_cancelled_between_publication_and_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    authority = tmp_path / "authority"
    app = launcher(None, False, authority=authority, fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    receipt = submit(app, path, "cancel")
    finish = Jobs.finish

    def cancel(jobs: Jobs, key: str, owner: str, intent: str, outcome: Progress) -> Job:
        assert outcome.state == "succeeded"
        jobs.cancel(key, jobs.inspect_job(key).revision)
        return finish(jobs, key, owner, intent, outcome)

    with monkeypatch.context() as patch:
        patch.setattr(Jobs, "finish", cancel)
        unconfirmed = app.run_worker(receipt.job_id, 1)
    assert unconfirmed.state == JobState.UNCERTAIN
    reopened = launcher(None, True, authority=authority)

    final = reopened.operations().reconcile(unconfirmed.id, unconfirmed.revision)

    assert final.state == JobState.CANCELLED
    assert dict(final.progress[0].outputs)["sha256"] == pin.sha256
    assert catalog.list(Kind.ARTIFACT)[0].ownership
    assert not catalog.list(Kind.MODEL)
    assert transfer.offsets == [0]


@pytest.mark.parametrize(("acquire", "name"), [(False, None), (False, "Before"), (True, None)])
def test_reconcile_confirms_committed_registration_after_rename_and_source_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acquire: bool, name: str | None
) -> None:
    transfer = Transfer()
    path, pin = source_for(tmp_path, transfer)
    authority = tmp_path / "authority"
    app = launcher(None, False, authority=authority, fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    if acquire:
        receipt = submit(app, path, "acquire")
        selected = app.store.roots.data / "blobs" / pin.sha256
    else:
        selected = tmp_path / "model"
        selected.write_bytes(transfer.body)
        options = (("display_name", name),) if name is not None else ()
        review = app.operations().preview(
            Request("models.add", str(selected), options), app.observe(Workspace.MODELS)
        )
        receipt = app.jobs.admit(review, "register")
    publish = Catalog.publish

    def interrupt(destination: Catalog, records: tuple[Resource, ...]) -> None:
        publish(destination, records)
        if records[-1].kind == Kind.MODEL:
            raise Problem(Reason.UNCERTAIN, "Lost registration acknowledgment")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "publish", interrupt)
        uncertain = app.run_worker(receipt.job_id, 1)
    assert uncertain.state == JobState.UNCERTAIN
    (model,) = catalog.list(Kind.MODEL)
    if name is None:
        assert dict(uncertain.progress[-1].outputs)["proof"] == model.fingerprint
    app.materials(catalog.identity).models.rename(model.id, "After", expected=model.fingerprint)
    selected.unlink()
    path.unlink()
    reopened = launcher(None, True, authority=authority)

    final = reopened.operations().reconcile(uncertain.id, uncertain.revision)

    assert final.state == JobState.SUCCEEDED
    assert dict(final.progress[-1].outputs)["model"] == model.id
    assert catalog.get(model.id).label == "After"
    assert reopened.diagnose("model", model.id)[0].reason == Reason.MISSING


def test_worker_reports_failed_registration_when_verified_bytes_are_invalid(tmp_path: Path) -> None:
    transfer = Transfer()
    path, _ = source_for(tmp_path, transfer)
    transfer.body = b"GGUF"
    pin = PinnedFile("w.gguf", URL, 4, hashlib.sha256(transfer.body).hexdigest())
    path.write_text(canonical({"schema": 1, "files": [asdict(pin)]}))
    app = launcher(None, False, authority=tmp_path / "authority", fetch=transfer)
    catalog = Catalog(app.store, app.store.initialize())
    receipt = submit(app, path, "malformed")

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.FAILED
    assert [part.state for part in job.progress] == ["succeeded", "failed"]
    assert not catalog.list(Kind.MODEL)
    assert submit(app, path, "new").job_id != job.id
