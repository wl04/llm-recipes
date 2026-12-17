import hashlib
import json
import sys
import time
from dataclasses import asdict, replace
from io import BufferedReader
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from tests.models.fixtures import gguf, safetensors
from tests.models.legacy import legacy_review


@pytest.mark.parametrize("action", ["add", "copy", "scan"])
@pytest.mark.parametrize("folder", [False, True])
def test_legacy_model_command_refuses_gguf_without_hashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    folder: bool,
) -> None:
    authority = tmp_path / "authority"
    app = launcher(None, True, authority=authority)
    app.store.initialize()
    source = tmp_path / "incoming"
    source.mkdir()
    weights = source / "weights.bin"
    weights.write_bytes(gguf("tiny"))
    monkeypatch.setattr("hashlib.file_digest", lambda *_: pytest.fail("Hashed GGUF weights"))

    status = main(
        ["--offline", "--json", "models", action, str(source if folder else weights)],
        authority=authority,
    )

    result = json.loads(capsys.readouterr().out)["error"]
    assert status == 3
    assert result["reason"] == Reason.UNSUPPORTED
    assert "models import" in result["detail"]
    assert not app.jobs.recent()
    assert weights.is_file()


@pytest.mark.parametrize("operation", ["models.add", "models.copy"])
def test_legacy_registration_keeps_sharded_safetensors_in_mixed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    store = app.store.initialize()
    source = tmp_path / "mixed"
    source.mkdir()
    (source / "a.safetensors").write_bytes(safetensors("a"))
    (source / "b.safetensors").write_bytes(safetensors("b"))
    index = {"weight_map": {"a": "a.safetensors", "b": "b.safetensors"}}
    (source / "model.safetensors.index.json").write_text(json.dumps(index))
    (source / "weights.gguf").write_bytes(gguf("tiny"))
    (source / "weights.bin").write_bytes(gguf("alias"))
    (source / "mtp-inventory.json").write_bytes(gguf("alias"))
    (source / "tensors").mkdir()
    (source / "tensors" / "unrelated.txt").touch()
    file_digest = hashlib.file_digest

    def reject_gguf_hash(stream: BufferedReader, algorithm: str) -> object:
        offset = stream.tell()
        assert stream.read(4) != b"GGUF", "Hashed excluded GGUF weights"
        stream.seek(offset)
        return file_digest(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", reject_gguf_hash)
    controls = app.operations(spawn=lambda *_: None)

    review = controls.preview(Request(operation, str(source)), app.observe(Workspace.MODELS))
    receipt = controls.approve(review, "non-gguf")
    assert isinstance(receipt, Receipt)
    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    (variant,) = app.materials(store).models.catalog.list(Kind.VARIANT)
    assert app.materials(store).variant(variant.id).format == "safetensors"
    assert {name for name, _ in variant.inputs} == {
        "a.safetensors",
        "b.safetensors",
        "model.safetensors.index.json",
    }


def test_add_keeps_review_when_ignored_gguf_moves_out_of_directory(tmp_path: Path) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    app.store.initialize()
    source = tmp_path / "mixed"
    source.mkdir()
    (source / "weights.safetensors").write_bytes(safetensors("weight"))
    ignored = source / "ignored.gguf"
    ignored.write_bytes(gguf("tiny"))
    operations = app.operations(spawn=lambda *_: None)
    snapshot = app.observe(Workspace.MODELS)
    request = Request("models.add", str(source))
    review = operations.preview(request, snapshot)

    ignored.rename(tmp_path / ignored.name)

    assert operations.preview(request, snapshot).digest == review.digest


def test_variant_uses_valid_non_gguf_parent_when_legacy_mixed_parent_is_broken(
    tmp_path: Path,
) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    store = app.store.initialize()
    source = tmp_path / "mixed"
    source.mkdir()
    (source / "weights.safetensors").write_bytes(safetensors("weight"))
    ignored = source / "ignored.gguf"
    ignored.write_bytes(gguf("tiny"))
    request = Request("models.add", str(source))
    previous = app.jobs.admit(legacy_review(app, request), "legacy")
    assert app.run_worker(previous.job_id, 1).state == JobState.SUCCEEDED
    models = app.materials(store).models
    (legacy,) = models.catalog.list(Kind.MODEL)
    # Force the unavailable legacy source to be tried first.
    first = replace(legacy, id="00000000-0000-0000-0000-000000000001")
    models.catalog.publish((first,))
    operations = app.operations(spawn=lambda *_: None)
    review = operations.preview(request, app.observe(Workspace.MODELS))
    receipt = operations.approve(review, "non-gguf")
    assert isinstance(receipt, Receipt)
    assert app.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    (variant,) = (
        item
        for item in models.catalog.list(Kind.VARIANT)
        if json.loads(item.payload)["format"] == "safetensors"
    )
    assert models.catalog.consumers(variant.id)[0] == first

    ignored.write_bytes(b"broken GGUF")

    assert models.variant(variant.id).format == "safetensors"


def test_approve_rejects_legacy_gguf_review_when_no_job_was_admitted(tmp_path: Path) -> None:
    app = launcher(None, True, authority=tmp_path / "authority")
    app.store.initialize()
    source = tmp_path / "weights.gguf"
    source.write_bytes(gguf("tiny"))
    review = legacy_review(app, Request("models.copy", str(source)))
    operations = app.operations(spawn=lambda *_: pytest.fail("unexpected spawn"))

    with pytest.raises(Problem, match="models import") as error:
        operations.approve(review, "new")

    assert error.value.reason == Reason.UNSUPPORTED
    assert operations.inspect_submission("new") is None


def test_preview_rejects_duplicate_display_names_in_one_request(tmp_path: Path) -> None:
    source = tmp_path / "weights.gguf"
    source.write_bytes(gguf("tiny"))
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    request = Request("models.add", str(source), (("display_name", "One"), ("display_name", "Two")))

    with pytest.raises(Problem) as caught:
        app.operations().preview(request, app.observe(Workspace.MODELS))

    assert caught.value.reason == Reason.INVALID


def test_preview_detects_replaced_model_without_registration(tmp_path: Path) -> None:
    source = tmp_path / "weights.safetensors"
    source.write_bytes(safetensors("tiny"))
    app = launcher(None, True, authority=tmp_path / "fixed")
    store = app.store.initialize()
    ops = app.operations(spawn=lambda *_: pytest.fail("unexpected spawn"))
    review = ops.preview(
        Request("models.add", str(source), offline=True), app.observe(Workspace.MODELS)
    )
    source.write_bytes(safetensors("changed"))

    changed = ops.approve(review, "request")

    assert isinstance(changed, Review)
    assert changed.digest != review.digest
    assert app.jobs.inspect_submission("request") is None
    assert not Catalog(app.store, store).list(Kind.MODEL)


def test_register_persists_exact_external_variants_and_exposes_drift(tmp_path: Path) -> None:
    source = tmp_path / "weights"
    source.write_bytes(gguf("tiny"))
    app = launcher(None, True, authority=tmp_path / "fixed")
    identity = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    review = legacy_review(app, Request("models.add", str(source)))
    receipt = app.jobs.admit(review, "one")

    final = app.run_worker(receipt.job_id, 1)

    assert final.state == JobState.SUCCEEDED
    catalog = Catalog(app.store, identity)
    (model,) = catalog.list(Kind.MODEL)
    (variant,) = catalog.list(Kind.VARIANT)
    (artifact,) = catalog.list(Kind.ARTIFACT)
    assert not artifact.ownership
    assert variant in catalog.consumers(artifact.id)
    assert model in catalog.consumers(variant.id)
    assert app.observe(Workspace.MODELS).rows[0].key == model.id
    summary = dict(app.observe(Workspace.MODELS).rows[0].details)
    assert summary["variants"] == 1
    assert summary["bytes"] == source.stat().st_size
    assert summary["ownership"] == "external"
    assert app.materials(identity).variant(variant.id).architecture == "tiny"
    source.write_bytes(gguf("changed"))
    assert any(check.reason == Reason.CHANGED for check in app.diagnose("model", model.id))
    with pytest.raises(Problem) as caught:
        app.materials(identity).variant(variant.id)
    assert caught.value.reason == Reason.CHANGED
    assert ops.approve(review, "one") == ops.inspect_submission("one")


def test_cli_resume_starts_detached_child_with_exact_approved_local_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    app = launcher(None, True, authority=authority)
    child = (
        "from pathlib import Path; import sys; from llm_recipes.worker import main; "
        "raise SystemExit(main(sys.argv[2:], authority=Path(sys.argv[1])))"
    )
    monkeypatch.setattr(
        type(app),
        "_worker_command",
        lambda self: (sys.executable, "-I", "-c", child, str(authority)),
    )
    app.store.initialize()
    source = tmp_path / "weights"
    source.write_bytes(gguf("tiny"))
    args = ["--offline", "--json", "models", "add", str(source)]
    review = legacy_review(app, Request("models.add", str(source)))
    receipt = app.jobs.admit(review, "recover")

    assert main(["--offline", "--json", "jobs", "resume", receipt.job_id], authority=authority) == 0

    deadline = time.monotonic() + 8
    while (job := app.jobs.inspect_job(receipt.job_id)).state in (
        JobState.RUNNING,
        JobState.QUEUED,
    ):
        if time.monotonic() > deadline:
            pytest.fail(f"Worker did not finish: {job.state}")
        time.sleep(0.02)
    assert job.state == JobState.SUCCEEDED
    source.unlink()
    status = main(
        [*args, "--approve", review.digest, "--submission-id", "recover"], authority=authority
    )
    assert status == 0
    assert len(app.jobs.recent()) == 1


def test_acquire_blocks_exact_missing_files_before_any_offline_request(tmp_path: Path) -> None:
    from tests.models.test_downloads import FILE

    source = tmp_path / "pin.json"
    source.write_text(canonical({"schema": 1, "files": [asdict(FILE)]}))
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    ops = app.operations()

    review = ops.preview(
        Request("models.acquire", str(source), offline=True), app.observe(Workspace.MODELS)
    )

    assert FILE.name in review.blockers[0]
    with pytest.raises(Problem):
        ops.approve(review, "offline")
    assert not app.jobs.recent()


def test_install_registers_materialized_release_without_executing_helpers(tmp_path: Path) -> None:
    from tests.runtimes.test_bundles import FILES, write_manifest

    source = tmp_path / "staged"
    for name, (role, content) in FILES.items():
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        path.chmod(0o755 if role == "helper" else 0o644)
    sha = write_manifest(source)
    app = launcher(None, True, authority=tmp_path / "fixed")
    identity = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    request = Request("runtimes.install", str(source), (("digest", sha),), True)
    review = ops.preview(request, app.observe(Workspace.RUNTIMES))
    receipt = ops.approve(review, "install")
    assert isinstance(receipt, Receipt)

    result = app.run_worker(receipt.job_id, 1)

    assert result.state == JobState.SUCCEEDED
    (release,) = Catalog(app.store, identity).list(Kind.RELEASE)
    assert sha in release.payload
    assert not Catalog(app.store, identity).list(Kind.INSTALLATION)
    assert app.observe(Workspace.RUNTIMES).rows[0].label == "strata"
    family = app.observe(Workspace.RUNTIMES).rows[0]
    assert dict(family.details)["releases"] == 1
    assert dict(family.details)["installations"] == 0
    assert app.materials(identity).release(release.id).sha256 == sha
    assert app.diagnose("runtime", family.key)[0].reason is None
    helper = app.store.roots.data / "bundles" / sha / next(iter(FILES))
    helper.chmod(0o600)
    assert app.diagnose("runtime", family.key)[0].reason == Reason.CHANGED


def test_reconcile_registers_only_a_verified_release_after_publication_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.runtimes.test_bundles import FILES, write_manifest

    source = tmp_path / "staged"
    for name, (role, content) in FILES.items():
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        path.chmod(0o755 if role == "helper" else 0o644)
    sha = write_manifest(source)
    app = launcher(None, True, authority=tmp_path / "fixed")
    identity = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    request = Request("runtimes.install", str(source), (("digest", sha),), True)
    review = ops.preview(request, app.observe(Workspace.RUNTIMES))
    receipt = ops.approve(review, "install")
    assert isinstance(receipt, Receipt)

    def interrupt(*_: object) -> None:
        raise Problem(Reason.UNCERTAIN, "Interrupted publication")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "publish", interrupt)
        uncertain = app.run_worker(receipt.job_id, 1)
    assert uncertain.state == JobState.UNCERTAIN
    assert not Catalog(app.store, identity).list(Kind.RELEASE)
    source.rename(tmp_path / "offline")

    final = ops.reconcile(uncertain.id, uncertain.revision)

    assert final.state == JobState.SUCCEEDED
    (release,) = Catalog(app.store, identity).list(Kind.RELEASE)
    assert dict(final.progress[0].outputs)["release"] == release.id
    assert release.ownership is None
