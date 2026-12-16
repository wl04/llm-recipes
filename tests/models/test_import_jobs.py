import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Receipt, Workspace
from llm_recipes.application.models.importing import TRANSFER, import_request, read_stamp
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.models.fixtures import gguf


@pytest.mark.parametrize("mode", ["move", "copy", "symlink", "hard-link"])
def test_import_registers_complete_gguf_set_without_content_hashes(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    sources = tmp_path / "incoming"
    sources.mkdir()
    paths = tuple(sources / f"summit-{index + 1:05}-of-00002.gguf" for index in range(2))
    for index, path in enumerate(paths):
        path.write_bytes(gguf("tiny", shard=index, count=2, tensor=f"weight.{index}"))
    counts = tuple(path.stat().st_ino for path in paths)
    other = sources / "README.md"
    other.write_text("Keep me.")
    backend_ops = backend.operations(spawn=lambda *_: None)

    def refuse_hash(*_arguments: object, **_keywords: object) -> None:
        pytest.fail("Import read a full-file digest")

    monkeypatch.setattr(hashlib, "file_digest", refuse_hash)

    request = import_request((sources,), mode)
    review = backend_ops.preview(request, backend.observe(Workspace.MODELS))
    directory = Path(str(dict(review.facts)["destination"]))
    assert not directory.exists()
    assert not backend.jobs.recent()
    receipt = backend_ops.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert other.read_text() == "Keep me."
    assert len([step for step in review.steps if step.kind == TRANSFER]) == 2
    models = backend.materials(backend.store.identity()).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    variant = models.variant(saved.id)
    assert tuple(file.name for file in variant.files) == tuple(path.name for path in paths)
    assert all(not file.sha256 for file in variant.files)
    for path, inode in zip(paths, counts, strict=True):
        destination = directory / path.name
        assert path.exists() == (mode != "move")
        assert destination.is_symlink() == (mode == "symlink")
        assert (destination.stat().st_ino == inode) == (mode != "copy")
    if mode == "copy":
        assert [item.completed for item in job.progress[:-1]] == [
            (directory / path.name).stat().st_size for path in paths
        ]


def test_import_refuses_review_when_an_approved_source_changes(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    backend_ops = backend.operations(spawn=lambda *_: None)
    review = backend_ops.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    inode = source.stat().st_ino
    os.utime(source, ns=(1, 1))

    result = backend_ops.approve(review, str(uuid4()))

    assert not isinstance(result, Receipt)
    assert result.digest != review.digest
    assert source.stat().st_ino == inode
    assert not backend.jobs.recent()


def test_import_detects_replaced_symlink_source_when_resolving_model(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    backend_ops = backend.operations(spawn=lambda *_: None)
    review = backend_ops.preview(
        import_request((source,), "symlink"), backend.observe(Workspace.MODELS)
    )
    receipt = backend_ops.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    replacement = tmp_path / "replacement.gguf"
    replacement.write_bytes(source.read_bytes())
    replacement.replace(source)
    models = backend.materials(backend.store.identity()).models
    (saved,) = models.catalog.list(Kind.VARIANT)

    with pytest.raises(Problem) as error:
        models.variant(saved.id)

    assert error.value.reason == Reason.CHANGED


@pytest.mark.parametrize("mode", ["move", "hard-link"])
def test_import_refuses_to_change_a_registered_file(tmp_path: Path, mode: str) -> None:
    from llm_recipes.application.contracts import Request

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    operations = backend.operations(spawn=lambda *_: None)
    old = operations.preview(Request("models.add", str(source)), backend.observe(Workspace.MODELS))
    receipt = operations.approve(old, str(uuid4()))
    assert isinstance(receipt, Receipt)
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED

    current = operations.preview(import_request((source,), mode), backend.observe(Workspace.MODELS))

    assert current.blockers == ("Source is already registered; use Copy or Symlink",)
    assert source.exists()


def test_imported_gguf_supports_strata_pack_planning(tmp_path: Path) -> None:
    from llm_recipes.adapters.strata import stage
    from llm_recipes.adapters.strata.conversion import pack
    from llm_recipes.infrastructure.docker.views import capture, conversion_view
    from tests.adapters.strata.fixture import gguf as strata_gguf

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(strata_gguf())
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    models = backend.materials(backend.store.identity()).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bundle = stage(
        Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts/strata", runtime
    )
    variant = models.variant(saved.id)

    conversion = pack(bundle, variant, False)
    mounts = conversion_view(conversion.files, bundle.source, backend.store.roots.data, "pack")
    inputs = tuple(item for item in mounts if item.target == "/model/summit.gguf")
    (model_mount,) = capture(inputs, {})

    assert model_mount.source == review.steps[0].target
    assert model_mount.inode == variant.files[0].inode
    assert conversion.role == "pack"


def test_import_reconciles_first_move_without_repeating_or_moving_other_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from llm_recipes.infrastructure.storage import import_library, import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    paths = tuple(tmp_path / f"summit-{index + 1:05}-of-00002.gguf" for index in range(2))
    for index, path in enumerate(paths):
        path.write_bytes(gguf("tiny", shard=index, count=2, tensor=f"weight.{index}"))
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request(paths), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    moved = Path(review.steps[0].target)

    def crash_after[**P](effect: Callable[P, object]) -> Callable[P, None]:
        def interrupted(*args: P.args, **kwargs: P.kwargs) -> None:
            effect(*args, **kwargs)
            raise SystemExit(1)

        return interrupted

    with monkeypatch.context() as patch:
        patch.setattr(import_library, "transfer", crash_after(import_transfer.transfer))
        with pytest.raises(SystemExit):
            backend.run_worker(receipt.job_id, 1)
    running = operations.inspect_job(receipt.job_id)

    recovered = operations.reconcile(running.id, running.revision)

    assert recovered.state == JobState.BLOCKED
    assert [step.state for step in recovered.progress] == ["succeeded", "unstarted", "unstarted"]
    assert moved.exists()
    assert not paths[0].exists()
    assert paths[1].exists()
    assert not backend.observe(Workspace.MODELS).rows

    verified_stamp = moved.stat()
    queued = operations.resume(recovered.id, recovered.revision)
    completed = backend.run_worker(queued.id, queued.revision)

    assert queued.id == receipt.job_id
    assert completed.state == JobState.SUCCEEDED, completed.progress
    assert moved.stat().st_ctime_ns == verified_stamp.st_ctime_ns
    assert moved.stat().st_ino == verified_stamp.st_ino
    assert not paths[1].exists()
    assert len(backend.observe(Workspace.MODELS).rows) == 1


@pytest.mark.parametrize(
    "boundary",
    [
        "unverified-move",
        "captured-move",
        "unfinished-copy",
        "staged-copy",
        "published-move",
        "published-copy",
        "published-hard-link",
        "published-symlink",
    ],
)
@pytest.mark.parametrize("change", ["unchanged", "replaced", "edited"])
def test_import_recovers_only_proven_effect_when_worker_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, change: str
) -> None:
    from llm_recipes.infrastructure.storage import import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    operations = backend.operations(spawn=lambda *_: None)
    phase, mode = boundary.split("-", 1)
    review = operations.preview(import_request((source,), mode), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    destination = Path(review.steps[0].target)
    staging = import_transfer.staging_path(destination, mode) if mode in {"move", "copy"} else None
    if phase == "unverified":
        interrupted_at = "_sync_parents"
    elif phase == "captured":
        interrupted_at = "_publish_rename"
    elif phase == "unfinished":
        interrupted_at = "_copy_bytes"
    elif phase == "staged":
        interrupted_at = "_link_descriptor"
    else:
        interrupted_at = "_after_effect"

    def crash(*_args: object) -> None:
        raise SystemExit(1)

    def crash_after_partial_write(_source_fd: int, partial_fd: int, *_args: object) -> None:
        os.write(partial_fd, b"GG")
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(
            import_transfer,
            interrupted_at,
            crash_after_partial_write if phase == "unfinished" else crash,
        )
        with pytest.raises(SystemExit):
            backend.run_worker(receipt.job_id, 1)
    running = operations.inspect_job(receipt.job_id)

    if change == "replaced":
        entry = destination if phase == "published" else staging
        assert entry is not None
        if entry.exists():
            entry.rename(tmp_path / "displaced")
        entry.write_bytes(gguf("tiny"))
    elif change == "edited":
        if phase == "published":
            entry = destination
        elif phase in {"unverified", "captured"}:
            assert staging is not None
            entry = staging
        else:
            entry = source
        original = entry.stat()
        payload = entry.read_bytes()
        entry.write_bytes(payload[:-1] + bytes((payload[-1] ^ 1,)))
        os.utime(entry, ns=(original.st_atime_ns, original.st_mtime_ns))
        modified = entry.stat()
        assert modified.st_ino == original.st_ino
        assert modified.st_mtime_ns == original.st_mtime_ns
        assert modified.st_ctime_ns != original.st_ctime_ns
    before = {entry.name: entry.lstat().st_ino for entry in destination.parent.iterdir()}

    recovered = operations.reconcile(running.id, running.revision)

    assert {entry.name: entry.lstat().st_ino for entry in destination.parent.iterdir()} == before
    unproven = phase == "unverified" or (phase == "published" and mode != "symlink")
    if change != "unchanged" or unproven:
        assert recovered.state == JobState.UNCERTAIN
        assert not backend.observe(Workspace.MODELS).rows
        return
    assert recovered.state == JobState.BLOCKED
    assert recovered.progress[0].state == ("succeeded" if phase == "published" else "unstarted")
    if phase == "published":
        actual = import_transfer.stamp(source if mode == "symlink" else destination)
        assert read_stamp(dict(recovered.progress[0].outputs)["stamp"]) == actual
    if phase == "captured":
        assert not source.exists()
        assert staging is not None
        assert staging.exists()
        assert recovered.actions == ("resume_queued",)
    elif phase in {"unfinished", "staged"}:
        assert source.exists()
        assert staging is not None
        assert not staging.exists()
    queued = operations.resume(recovered.id, recovered.revision)
    completed = backend.run_worker(queued.id, queued.revision)
    assert completed.state == JobState.SUCCEEDED
    assert destination.exists()
    assert staging is None or not staging.exists()


@pytest.mark.parametrize("registered", [False, True])
def test_import_reconcile_records_proven_success_when_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    from llm_recipes.infrastructure.database.jobs import Jobs

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    finish = Jobs.finish

    def crash_before_finish[**P](effect: Callable[P, object]) -> Callable[P, object]:
        def interrupted(*args: P.args, **kwargs: P.kwargs) -> object:
            job = operations.inspect_job(receipt.job_id)
            if (job.progress[0].state == "succeeded") == registered:
                backend.jobs.cancel(job.id, job.revision)
                raise SystemExit(1)
            return effect(*args, **kwargs)

        return interrupted

    with monkeypatch.context() as patch:
        patch.setattr(Jobs, "finish", crash_before_finish(finish))
        with pytest.raises(SystemExit):
            backend.run_worker(receipt.job_id, 1)
    running = operations.inspect_job(receipt.job_id)

    recovered = operations.reconcile(running.id, running.revision)

    assert recovered.progress[0].state == "succeeded"
    assert recovered.state == (JobState.SUCCEEDED if registered else JobState.CANCELLED)
    assert recovered.progress[-1].state == ("succeeded" if registered else "unstarted")
    assert bool(backend.observe(Workspace.MODELS).rows) == registered


def test_import_retains_changed_capture_when_resume_worker_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from llm_recipes.infrastructure.storage import import_library, import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    destination = Path(review.steps[0].target)
    staging = import_transfer.staging_path(destination, "move")

    def crash(*_args: object) -> None:
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(import_transfer, "_publish_rename", crash)
        with pytest.raises(SystemExit):
            backend.run_worker(receipt.job_id, 1)
    running = operations.inspect_job(receipt.job_id)
    recovered = operations.reconcile(running.id, running.revision)
    queued = operations.resume(recovered.id, recovered.revision)
    before = staging.stat()

    def change_capture[**P, T](effect: Callable[P, T]) -> Callable[P, T]:
        def changed(*args: P.args, **kwargs: P.kwargs) -> T:
            staging.chmod(0o400)
            return effect(*args, **kwargs)

        return changed

    monkeypatch.setattr(import_library, "transfer", change_capture(import_transfer.transfer))
    blocked = backend.run_worker(queued.id, queued.revision)

    assert blocked.state == JobState.UNCERTAIN
    assert not source.exists()
    assert not destination.exists()
    assert os.path.samestat(staging.stat(), before)
    assert staging.stat().st_mtime_ns == before.st_mtime_ns
