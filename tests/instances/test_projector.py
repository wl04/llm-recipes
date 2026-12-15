import json
import os
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import assessment, conversion, outputs
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.profiles import Profile
from llm_recipes.application.removal import FORGET, STORAGE, request
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical
from tests.instances.external import External, Process
from tests.instances.test_prepare import selected
from tests.instances.test_projector_pins import manifest
from tests.instances.test_runtime import approve, preview
from tests.instances.test_temporary import results, verify
from tests.instances.test_verification import API
from tests.models.fixtures import gguf
from tests.models.test_downloads import Transfer

SOURCE = gguf("clip", dtype=30, payload=8)
RESULT = b"synthetic q8 projector"
PIN = PinnedFile(
    "vision.gguf", "https://example.invalid/v1/vision.gguf", len(SOURCE), sha256(SOURCE).hexdigest()
)


def setup_projector(
    root: Path, patch: pytest.MonkeyPatch, run: External, *, enabled: bool = True
) -> tuple[Launcher, Profile, Transfer]:
    transfer = Transfer()
    transfer.body = SOURCE
    backend, original = selected(root, run)
    app = replace(backend, fetch=transfer)
    models = app.editor().materials.models
    pin = models.pin_projector(manifest(root / "source.json", PIN))
    (root / "source.json").unlink()
    draft = replace(original.draft, assets=(("projector", pin),), settings=(("vision", enabled),))
    profile = app.profiles().edit(original.id, 1, draft)
    patch.setattr(assessment, "PROJECTOR_SOURCE", (PIN.size, PIN.sha256))
    for module in (conversion, outputs):
        patch.setattr(module, "PROJECTOR_SIZE", len(RESULT))
        patch.setattr(module, "PROJECTOR_SHA256", sha256(RESULT).hexdigest())
    pack = Process.convert

    def convert(process: Process) -> None:
        if process.args[-1] != "projector":
            pack(process)
            return
        assert "--network=none" in process.args
        assert process.mounts["/model/vision.gguf"].read_bytes() == SOURCE
        (process.mounts["/output"] / "projector.gguf").write_bytes(RESULT)

    patch.setattr(Process, "convert", convert)
    return app, profile, transfer


def test_prepare_acquires_builds_and_converts_exact_projector_then_reuses_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    prepare = Request("prepare", profile.id)
    review = preview(app, prepare)
    assert not review.blockers
    (download,) = [s for s in review.steps if s.kind == "download"]
    (image,) = [s for s in review.steps if s.kind == "build-image"]
    (projector,) = [s for s in review.steps if dict(s.inputs).get("role") == "projector"]
    assert download.target == PIN.sha256
    assert dict(download.inputs)["file"] == canonical(asdict(PIN))
    assert download.size == len(SOURCE)
    assert download.access == ("network",)
    assert "blob:" + PIN.sha256 in review.claims
    assert projector.requires == (download.target, image.target)
    assert not transfer.offsets
    assert not run.effects
    with pytest.raises(Problem):
        preview(app, Request("instances.start", profile.id))
    assert not transfer.offsets

    job = app.run_worker(approve(app, review, "all"), 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert transfer.offsets == [0]
    assert run.effects.count("build") == 1
    assert run.effects.count("start") == 2
    offline = replace(app, offline=True)
    repeated = preview(offline, prepare)
    assert not repeated.blockers
    assert not repeated.steps
    resources = json.loads(str(dict(repeated.facts)["resources"]))
    assert [r["state"] for r in resources if r["role"] == "projector"] == ["verified"]
    launch = preview(offline, Request("instances.start", profile.id))
    assert "/model/projector.gguf" in str(launch.steps)
    assert transfer.offsets == [0]
    assert app.profiles().get(profile.id) == profile
    catalog = app.profiles().catalog
    (artifact,) = [r for r in catalog.list(Kind.ARTIFACT) if r.ownership]
    for mode, key in (
        (STORAGE, artifact.id),
        (STORAGE, projector.target),
        (FORGET, profile.draft.assets[0][1]),
    ):
        assert preview(app, request(mode, (key,))).blockers


@pytest.mark.parametrize("mode", ["offline", "disabled", "incorrect", "corrupt", "changed"])
def test_prepare_never_fetches_unapproved_projector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run, enabled=mode != "disabled")
    prepare = Request("prepare", profile.id)
    original = preview(app, prepare)
    if mode == "offline":
        blocked = preview(replace(app, offline=True), prepare)
        assert any(PIN.sha256 in reason for reason in blocked.blockers)
    elif mode == "disabled":
        assert not original.blockers
        assert not any(s.kind == "download" for s in original.steps)
        assert PIN.sha256 not in str(original)
    elif mode == "corrupt":
        directory = app.store.roots.data / "blobs"
        directory.mkdir(mode=0o700)
        (directory / PIN.sha256).write_bytes(b"x" * PIN.size)
        (directory / PIN.sha256).chmod(0o600)
        with pytest.raises(Problem) as error:
            preview(app, prepare)
        assert error.value.reason == Reason.CHANGED
    else:
        file = (
            replace(PIN, sha256="c" * 64)
            if mode == "incorrect"
            else replace(PIN, url=PIN.url.replace("/v1/", "/v2/"))
        )
        key = app.editor().materials.models.pin_projector(manifest(tmp_path / "new.json", file))
        draft = replace(profile.draft, assets=(("projector", key),))
        app.profiles().edit(profile.id, 2, draft)
        proposed = app.operations(spawn=lambda *_: None).approve(original, "stale")
        assert isinstance(proposed, Review)
        assert proposed.digest != original.digest
        assert bool(proposed.blockers) == (mode == "incorrect")
        assert not app.jobs.inspect_submission("stale")
    assert not transfer.offsets
    assert not run.effects


def test_reconcile_confirms_download_gap_without_repeating_transfer_or_remaining_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    prepare = Request("prepare", profile.id)
    key = approve(app, preview(app, prepare), "gap")
    unlink = os.unlink

    def interrupt(path: str, *, dir_fd: int | None = None) -> None:
        if path == PIN.sha256 + ".part":
            raise OSError("interrupted")
        unlink(path, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    effects = run.effects.copy()

    recovered = app.operations().reconcile(key, pending.revision)

    assert recovered.state == JobState.BLOCKED
    assert run.effects == effects
    assert transfer.offsets == [0]
    assert any(r.ownership for r in app.profiles().catalog.list(Kind.ARTIFACT))
    assert not any(s.kind == "download" for s in preview(app, prepare).steps)


def test_prepare_resumes_partial_only_on_new_approval_after_failed_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    prepare = Request("prepare", profile.id)
    transfer.body = SOURCE[:16]
    failed = app.run_worker(approve(app, preview(app, prepare), "truncated"), 1)
    assert failed.state == JobState.FAILED
    assert "start" not in run.effects
    transfer.body = SOURCE
    review = preview(app, prepare)
    assert transfer.offsets == [0]
    facts = dict(review.facts)
    resources = json.loads(str(facts["resources"]))
    (asset,) = [r for r in resources if r["role"] == "projector"]
    assert asset["state"] == "incomplete"
    assert asset["partial"] == 16
    assert int(str(facts["peak_disk"])) - int(str(facts["additional_disk"])) == 16

    completed = app.run_worker(approve(app, review, "remainder"), 1)

    assert completed.state == JobState.SUCCEEDED, completed.progress
    assert transfer.offsets == [0, 16]


@pytest.mark.parametrize("published", [False, True])
def test_reconcile_releases_claims_when_cancel_races_projector_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    review = preview(app, Request("prepare", profile.id))
    key = approve(app, review, "cancel")
    unlink = os.unlink

    def interrupt(path: str, *, dir_fd: int | None = None) -> None:
        unlink(path, dir_fd=dir_fd)
        if path == PIN.sha256 + ".part":
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)

    if published:
        monkeypatch.setattr(os, "unlink", interrupt)
    else:
        app.jobs.cancel(key, 1)
    job = app.run_worker(key, 1)
    if job.state == JobState.UNCERTAIN:
        job = app.operations().reconcile(job.id, job.revision)

    assert job.state == JobState.CANCELLED, job.progress
    assert transfer.offsets == ([0] if published else [])
    assert "start" not in run.effects
    assert any(r.ownership for r in app.profiles().catalog.list(Kind.ARTIFACT)) == published
    assert not preview(app, request("history", (job.id,))).blockers


def test_approve_blocks_concurrent_model_acquisition_against_projector_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, External())
    path = manifest(tmp_path / "parallel.json", PIN)
    acquisition = preview(app, Request("models.acquire", str(path)))
    approve(app, preview(app, Request("prepare", profile.id)), "prepare")

    with pytest.raises(Problem) as error:
        approve(app, acquisition, "also-download")

    assert error.value.reason == Reason.CONFLICT
    assert not transfer.offsets


def test_prepare_preserves_cache_without_adoption_when_identical_bytes_win_after_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, External())
    review = preview(app, Request("prepare", profile.id))
    key = approve(app, review, "raced")
    directory = app.store.roots.data / "blobs"
    directory.mkdir(mode=0o700)
    path = directory / PIN.sha256
    path.write_bytes(SOURCE)
    path.chmod(0o600)
    original = path.stat()

    job = app.run_worker(key, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert path.stat().st_ino == original.st_ino
    assert not any(r.ownership for r in app.profiles().catalog.list(Kind.ARTIFACT))
    assert not transfer.offsets


def test_prepare_rejects_unowned_partial_before_any_external_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    directory = app.store.roots.data / "blobs"
    directory.mkdir(mode=0o700)
    path = directory / (PIN.sha256 + ".part")
    path.write_bytes(SOURCE[:16])
    path.chmod(0o600)

    with pytest.raises(Problem) as error:
        preview(app, Request("prepare", profile.id))

    assert error.value.reason == Reason.CHANGED
    assert path.read_bytes() == SOURCE[:16]
    assert not run.effects
    assert not transfer.offsets


@pytest.mark.parametrize("cached", [False, True])
def test_prepare_verifies_temporary_instance_using_exact_projector_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    run = External()
    backend, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(backend, verifier=Verifier(api))
    if cached:
        initial = preview(app, Request("prepare", profile.id))
        first = app.run_worker(approve(app, initial, "prepare"), 1)
        assert first.state == JobState.SUCCEEDED
        app = replace(app, offline=True)
    review = preview(app, verify(profile.id, profile.id))
    assert review.steps[-1].kind == "verify"
    assert PIN.sha256 in review.steps[-1].requires
    assert not api.requests

    final = app.run_worker(approve(app, review, "verify"), 1)

    assert final.state == JobState.SUCCEEDED, final.progress
    assert transfer.offsets == [0]
    assert run.effects.count("build") == 1
    (service,) = [p for p in run.processes.values() if "/output" not in p.mounts]
    assert service.mounts["/model/projector.gguf"].read_bytes() == RESULT
    assert service.status == "exited"
    assert results(app)[0]["checks"] == {"model": "passed", "inference": "passed"}


def test_prepare_reuses_download_and_image_after_interrupted_projector_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run)
    prepare = Request("prepare", profile.id)

    def interrupt(process: Process) -> None:
        if process.args[-1] == "projector":
            run.lost = "wait"

    run.after = interrupt
    key = approve(app, preview(app, prepare), "projector")
    interrupted = app.run_worker(key, 1)
    assert interrupted.state == JobState.UNCERTAIN
    effects = run.effects.copy()
    before = preview(app, prepare)
    assert all(s.kind == "convert" for s in before.steps)
    assert any(dict(s.inputs)["role"] == "projector" for s in before.steps)

    recovered = app.operations().reconcile(key, interrupted.revision)

    assert recovered.state in (JobState.BLOCKED, JobState.SUCCEEDED), recovered.progress
    assert run.effects == effects
    assert transfer.offsets == [0]
    assert all(dict(s.inputs).get("role") == "pack" for s in preview(app, prepare).steps)


def test_retry_blocks_outstanding_projector_download_when_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, External())
    transfer.body = SOURCE[:16]
    review = preview(app, Request("prepare", profile.id))
    failed = app.run_worker(approve(app, review, "truncated"), 1)
    assert failed.state == JobState.FAILED
    offline = replace(app, offline=True)

    retry = offline.operations().retry_failed(failed.id, failed.revision)

    assert retry.offline
    assert [step.kind for step in retry.steps] == ["download"]
    assert any(PIN.sha256 in reason for reason in retry.blockers)
    with pytest.raises(Problem) as error:
        approve(offline, retry, "offline")
    assert error.value.reason == Reason.BLOCKED
    assert app.jobs.inspect_submission("offline") is None
    assert transfer.offsets == [0]


def test_review_binds_conversion_and_verification_mounts_to_dispatched_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, profile, _ = setup_projector(tmp_path, monkeypatch, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(backend, verifier=Verifier(api))
    review = preview(app, verify(profile.id, profile.id))
    resources = json.loads(str(dict(review.facts)["resources"]))
    planned = {row["key"]: row["mounts"] for row in resources if "mounts" in row}
    steps = [s for s in review.steps if s.kind in ("convert", "verify")]
    assert set(planned) == {s.target for s in steps}
    assert not run.effects

    final = app.run_worker(approve(app, review, "mounts"), 1)

    assert final.state == JobState.SUCCEEDED, final.progress
    roots: dict[str, Path] = {}
    for step, process in zip(steps, run.processes.values(), strict=True):
        if step.kind == "convert":
            roots[step.target] = process.mounts["/output"]
        bindings = {m["target"]: m for m in planned[step.target]}
        scratch = bindings.pop("/tmp")
        assert scratch["source"] == "tmpfs:" + process.value("--tmpfs")
        assert scratch["access"] == "read-write"
        assert bindings.keys() == process.mounts.keys()
        for name, path in process.mounts.items():
            item = bindings[name]
            source = item["source"]
            if item["slot"]:
                root = roots[item["slot"]]
                assert root.parent == app.store.roots.data / "conversions"
                source = source.replace("{intent}", root.name)
            assert str(path) == source
            assert item["access"] == ("read-write" if name == "/output" else "read-only")
            (spec,) = [value for value in process.args if f",dst={name}," in value]
            assert ("readonly" in spec.split(",")) == (item["access"] == "read-only")
        if step.kind == "verify":
            assert {"/model/pack", "/model/projector.gguf"} <= bindings.keys()
            assert {m["slot"] for m in bindings.values() if m["slot"]} == roots.keys()
