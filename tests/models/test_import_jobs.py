import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from io import BufferedReader
from pathlib import Path
from textwrap import dedent
from types import ModuleType
from unittest.mock import Mock
from uuid import uuid4

import pytest

from llm_recipes.adapters.radiance import adapter as radiance_adapter
from llm_recipes.adapters.strata import assessment as strata_assessment
from llm_recipes.adapters.strata import mtp
from llm_recipes.adapters.tabbyapi.layout import layout
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Receipt, Workspace
from llm_recipes.application.models.importing import TRANSFER, import_request, read_stamp
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.adapters.tabbyapi.fixture import write_model
from tests.models.fixtures import gguf
from tests.models.import_fixture import queue_import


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


def _write_mtp(root: Path, *, nested: bool) -> tuple[Path, Path, Path]:
    root.mkdir()
    blob_root = root / "tensors" if nested else root
    blob_root.mkdir(exist_ok=True)
    payload = blob_root / "mtp.test.bin"
    payload.write_bytes(b"ok")
    inventory, manifest = root / "mtp-inventory.json", root / "mtp-manifest.json"
    row = {"name": "mtp.test", "shape": [1], "dtype": "BF16"}
    inventory.write_text(
        json.dumps(
            {
                "repo": f"https://huggingface.co/{mtp.REPOSITORY}/resolve/{mtp.REVISION}/",
                "total_bytes": 2,
                "tensors": [
                    {**row, "shard": "model.safetensors", "start": 0, "end": 1, "bytes": 2}
                ],
            }
        )
    )
    manifest.write_text(
        json.dumps(
            [{**row, "file": "tensors/mtp.test.bin", "sha256": hashlib.sha256(b"ok").hexdigest()}]
        )
    )
    return inventory, manifest, payload


@pytest.mark.parametrize(("nested", "explicit"), [(False, False), (True, False), (True, True)])
def test_import_registers_complete_mtp_set(tmp_path: Path, nested: bool, explicit: bool) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    source = tmp_path / "draft"
    paths = _write_mtp(source, nested=nested)
    operations = backend.operations(spawn=lambda *_: None)

    request = import_request(paths if explicit else (source,), "copy")
    review = operations.preview(request, backend.observe(Workspace.MODELS))
    assert not review.blockers
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    variant = models.variant(saved.id)
    assert (variant.format, variant.tensors) == ("strata-mtp", ("mtp.test",))
    assert {file.name: file.sha256 for file in variant.files} == {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths
    }
    assert variant.metadata == mtp.PINS


@pytest.mark.parametrize("mode", ["copy", "symlink"])
def test_import_snapshot_registers_mtp_folder_when_records_and_tensors_are_links(
    tmp_path: Path, mode: str
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    cache = tmp_path / "models--test--mtp"
    snapshot = cache / "snapshots" / ("c" * 40)
    snapshot.parent.mkdir(parents=True)
    blobs = cache / "blobs"
    blobs.mkdir()
    files = _write_mtp(snapshot, nested=True)
    targets = {}
    for entry in files:
        target = blobs / hashlib.sha256(entry.read_bytes()).hexdigest()
        entry.rename(target)
        entry.symlink_to(os.path.relpath(target, entry.parent))
        targets[entry] = target
    operations = backend.operations(spawn=lambda *_: None)
    request = import_request((snapshot,), mode)
    review = operations.preview(request, backend.observe(Workspace.MODELS))
    assert not review.blockers

    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    variant = models.variant(saved.id)
    assert variant.format == "strata-mtp"
    assert {file.name: file.sha256 for file in variant.files} == {
        entry.name: target.name for entry, target in targets.items()
    }
    assert all(entry.is_symlink() and entry.samefile(target) for entry, target in targets.items())


@pytest.mark.parametrize("remove", [False, True])
def test_import_refuses_inconsistent_mtp_tensor_table_before_move(
    tmp_path: Path, remove: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "draft"
    inventory, manifest, payload = _write_mtp(source, nested=True)
    if remove:
        payload.unlink()
    else:
        payload.write_bytes(b"no")
    operations = backend.operations(spawn=lambda *_: None)
    request = import_request((source,))

    with pytest.raises(Problem, match=r"MTP (source differs|tensor range)"):
        operations.preview(request, backend.observe(Workspace.MODELS))

    assert inventory.is_file()
    assert manifest.is_file()
    assert not backend.jobs.recent()


@pytest.fixture
def snapshot_entry(tmp_path: Path) -> tuple[Path, Path]:
    cache = tmp_path / "models--test--example"
    snapshot = cache / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    blob = cache / "blobs" / ("b" * 64)
    blob.parent.mkdir()
    blob.write_bytes(gguf("tiny"))
    entry = snapshot / "logical-name.gguf"
    entry.symlink_to(Path("../../blobs") / blob.name)
    return entry, blob


@pytest.mark.parametrize(("mode", "folder"), [("copy", True), ("symlink", False)])
def test_import_snapshot_preserves_logical_name_without_touching_cache(
    tmp_path: Path, snapshot_entry: tuple[Path, Path], mode: str, folder: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    entry, blob = snapshot_entry
    before = blob.stat()
    operations = backend.operations(spawn=lambda *_: None)

    request = import_request((entry.parent if folder else entry,), mode)
    review = operations.preview(request, backend.observe(Workspace.MODELS))
    assert not review.blockers
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    destination = Path(review.steps[0].target)
    assert (dict(review.steps[0].inputs)["source"], destination.name) == (str(entry), entry.name)
    assert destination.is_symlink() == (mode == "symlink")
    if mode == "symlink":
        assert destination.readlink() == blob
    assert destination.read_bytes() == blob.read_bytes()
    assert blob.stat().st_ctime_ns == before.st_ctime_ns
    assert blob.stat().st_nlink == before.st_nlink
    assert entry.is_symlink()
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    assert [file.name for file in models.variant(saved.id).files] == [entry.name]


def test_preview_refuses_repeat_when_snapshot_link_was_replaced_to_same_blob(
    tmp_path: Path, snapshot_entry: tuple[Path, Path]
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    entry, _ = snapshot_entry
    receipt = queue_import(backend, entry, "import-snapshot", name="Summit")
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    request = import_request((entry.parent,), "copy")
    operations = backend.operations()
    repeat = operations.preview(request, backend.observe(Workspace.MODELS))
    assert dict(repeat.facts)["duplicate_model"] == "Summit"
    replacement = entry.with_suffix(".link")
    replacement.symlink_to(entry.readlink())
    replacement.replace(entry)

    review = operations.preview(request, backend.observe(Workspace.MODELS))

    assert "duplicate_model" not in dict(review.facts)
    assert not review.steps
    assert "source changed" in review.blockers[0].lower()


@pytest.mark.parametrize(("mode", "linked"), [("move", True), ("hard-link", True), ("move", False)])
def test_import_snapshot_refuses_modes_that_modify_cache(
    tmp_path: Path, snapshot_entry: tuple[Path, Path], mode: str, linked: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    entry, blob = snapshot_entry
    if not linked:
        entry.unlink()
        entry.write_bytes(blob.read_bytes())
    operations = backend.operations(spawn=lambda *_: None)

    review = operations.preview(import_request((entry,), mode), backend.observe(Workspace.MODELS))

    assert review.blockers == ("Pinned snapshot imports require Copy or Symlink",)
    assert not review.steps
    assert entry.exists()
    assert blob.exists()


@pytest.mark.parametrize("during_copy", [False, True])
def test_import_snapshot_refuses_retargeted_entry_after_admission(
    tmp_path: Path,
    snapshot_entry: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    during_copy: bool,
) -> None:
    from llm_recipes.infrastructure.storage import import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    entry, blob = snapshot_entry
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((entry,), "copy"), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    replacement = blob.with_name("c" * 64)
    replacement.write_bytes(blob.read_bytes())

    def retarget() -> None:
        entry.unlink()
        entry.symlink_to(Path("../../blobs") / replacement.name)

    if during_copy:
        copy = import_transfer._copy_bytes

        def copy_then_retarget[**P](effect: Callable[P, None]) -> Callable[P, None]:
            def perform(*args: P.args, **kwargs: P.kwargs) -> None:
                effect(*args, **kwargs)
                retarget()

            return perform

        monkeypatch.setattr(import_transfer, "_copy_bytes", copy_then_retarget(copy))
        job = backend.run_worker(receipt.job_id, 1)
        assert job.state == JobState.UNCERTAIN
        assert "Snapshot link changed" in job.progress[0].detail
    else:
        retarget()
        with pytest.raises(Problem, match="Review changed"):
            backend.run_worker(receipt.job_id, 1)
    assert not Path(review.steps[0].target).exists()
    assert blob.exists()
    assert replacement.exists()


@pytest.mark.parametrize("mode", ["copy", "symlink"])
def test_import_snapshot_checks_link_after_recording_stage(
    tmp_path: Path,
    snapshot_entry: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from llm_recipes.infrastructure.database.jobs import Jobs

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    entry, blob = snapshot_entry
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((entry,), mode), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    replacement = blob.with_name("c" * 64)
    replacement.write_bytes(blob.read_bytes())
    stage = Jobs.record_import_stage

    def retarget_after[**P](record: Callable[P, None]) -> Callable[P, None]:
        def perform(*args: P.args, **kwargs: P.kwargs) -> None:
            record(*args, **kwargs)
            entry.unlink()
            entry.symlink_to(Path("../../blobs") / replacement.name)

        return perform

    monkeypatch.setattr(Jobs, "record_import_stage", retarget_after(stage))

    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.UNCERTAIN
    assert "Snapshot link changed" in job.progress[0].detail
    assert not Path(review.steps[0].target).exists()


@pytest.mark.parametrize("layout", ["linked", "duplicate"])
def test_import_refuses_untrusted_mtp_tensor_directory(tmp_path: Path, layout: str) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "draft"
    _, _, payload = _write_mtp(source, nested=True)
    if layout == "linked":
        outside = payload.parent.rename(tmp_path / "outside")
        payload.parent.symlink_to(outside, target_is_directory=True)
        message = "Expected a local tensor directory"
    else:
        (source / payload.name).write_bytes(payload.read_bytes())
        message = "Model member names must be unique"
    operations = backend.operations(spawn=lambda *_: None)
    request = import_request((source,))

    with pytest.raises(Problem, match=message):
        operations.preview(request, backend.observe(Workspace.MODELS))

    assert not backend.jobs.recent()


@pytest.fixture(params=["rad", "projector"])
def pinned_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Path:
    module: ModuleType
    if request.param == "rad":
        source = tmp_path / "arbitrary-name.rad"
        source.write_bytes(b"fixture radiance model")
        module, constant = radiance_adapter, "MODEL_PIN"
    else:
        source = tmp_path / "vision.gguf"
        source.write_bytes(gguf("clip", dtype=30, payload=8))
        module, constant = strata_assessment, "PROJECTOR_SOURCE"
    monkeypatch.setattr(
        module, constant, (source.stat().st_size, hashlib.sha256(source.read_bytes()).hexdigest())
    )
    return source


def test_import_registers_exact_pin_for_pinned_asset(tmp_path: Path, pinned_source: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    expected_digest = hashlib.sha256(pinned_source.read_bytes()).hexdigest()
    operations = backend.operations(spawn=lambda *_: None)

    review = operations.preview(import_request((pinned_source,)), backend.observe(Workspace.MODELS))
    assert not review.blockers
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    variant = models.variant(saved.id)
    (file,) = variant.files
    assert (file.name, file.sha256) == (pinned_source.name, expected_digest)
    assert not pinned_source.exists()
    if pinned_source.suffix == ".gguf":
        assert strata_assessment.supports_projector(variant) is True
    else:
        assert (variant.format, file.size) == ("rad", radiance_adapter.MODEL_PIN[0])


def test_import_observation_rejects_same_size_pinned_payload_edit(
    tmp_path: Path, pinned_source: Path
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(import_request((pinned_source,)), backend.observe(Workspace.MODELS))
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    models = backend.materials(store).models
    (model,) = models.catalog.list(Kind.MODEL)
    target = Path(review.steps[0].target)
    content = target.read_bytes()
    target.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))

    with pytest.raises(Problem, match="Asset SHA-256 does not match its pin"):
        models.inspect_model(model.id)


@pytest.mark.parametrize("wrong_size", [False, True])
def test_import_refuses_wrong_pinned_asset_before_move(
    tmp_path: Path, pinned_source: Path, wrong_size: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    content = pinned_source.read_bytes()
    replacement = content + b"!" if wrong_size else content[:-1] + bytes([content[-1] ^ 1])
    if wrong_size and pinned_source.suffix == ".gguf":
        replacement = gguf("clip", dtype=30, elements=8, payload=16)
    pinned_source.write_bytes(replacement)
    operations = backend.operations(spawn=lambda *_: None)

    review = operations.preview(import_request((pinned_source,)), backend.observe(Workspace.MODELS))

    assert review.blockers
    assert "pin" in review.blockers[0]
    assert not review.steps
    assert pinned_source.read_bytes() == replacement
    assert not backend.jobs.recent()


@pytest.mark.parametrize(("mode", "native"), [("copy", True), ("symlink", False)])
def test_import_registers_tabbyapi_layout_without_hashing_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, native: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    source = write_model(tmp_path / "tabby", native=native, split=True)
    (source / "README.md").write_text("Not part of the model")
    operations = backend.operations(spawn=lambda *_: None)
    file_digest = hashlib.file_digest

    def check_digest(stream: BufferedReader, algorithm: str) -> object:
        name = Path(os.readlink(f"/proc/self/fd/{stream.fileno()}")).name
        assert not name.endswith(".safetensors"), "Hashed SafeTensors weights"
        return file_digest(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", check_digest)

    review = operations.preview(import_request((source,), mode), backend.observe(Workspace.MODELS))
    assert not review.blockers
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    job = backend.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    variant = models.variant(saved.id)
    geometry = layout(variant)
    assert geometry is not None
    assert geometry.bits == (4 if native else None)
    assert {file.name for file in variant.files} == {
        path.name for path in source.iterdir() if path.name != "README.md"
    }
    assert all(not file.sha256 for file in variant.files if file.name.endswith(".safetensors"))
    assert (
        dict(geometry.geometry.tokenizer)["tokenizer.json"]
        == hashlib.sha256((source / "tokenizer.json").read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("invalid_rad", ["controls", "undecodable", "many"])
def test_import_admits_valid_neighbor_with_safe_bounded_rad_exclusions(
    tmp_path: Path, invalid_rad: str
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "mixed"
    source.mkdir()
    model = source / "good.gguf"
    model.write_bytes(gguf("tiny"))
    if invalid_rad == "controls":
        (source / "bidirectional\u200fline\u2028break.rad").touch()
    elif invalid_rad == "undecodable":
        (source / os.fsdecode(b"bad-\xff.rad")).touch()
    else:
        for index in range(1_600):
            (source / f"{index:04d}-{'λ' * 118}.rad").touch()
    ops = backend.operations(spawn=lambda *_: None)

    review = ops.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    receipt = ops.approve(review, "reviewed-neighbor")

    assert isinstance(receipt, Receipt)
    assert not review.blockers
    assert review.warnings
    assert all(warning.isprintable() for warning in review.warnings)
    if invalid_rad == "many":
        assert len(review.warnings) < 20
        assert any("more invalid RAD candidates excluded" in item for item in review.warnings)
    assert model.exists()
    job = backend.run_worker(receipt.job_id, 1)
    assert job.state == JobState.SUCCEEDED
    assert len(backend.materials(receipt.store).models.catalog.list(Kind.MODEL)) == 1


@pytest.mark.parametrize("mode", [None, "copy", "symlink", "hard-link"])
@pytest.mark.parametrize("oversized", [False, True])
def test_import_validates_catalog_representation_before_transfer(
    tmp_path: Path, mode: str | None, oversized: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    source = write_model(tmp_path / "tabby")
    weights = source / "model.safetensors"
    count = 10_000 if oversized else 100
    tensors = {
        f"layer.{index:05d}.{'tensor_name_' * 8}weight": {
            "dtype": "U8",
            "shape": [1],
            "data_offsets": [index, index + 1],
        }
        for index in range(count)
    }
    header = json.dumps(tensors).encode()
    weights.write_bytes(len(header).to_bytes(8, "little") + header + bytes(count))
    before = {path: (path.stat().st_ino, path.read_bytes()) for path in source.iterdir()}
    models = backend.materials(store).models
    (candidate,) = models.discover_import((source,)).scan.variants
    assert len(candidate.tensors) == count
    operations = backend.operations(spawn=lambda *_: None)
    request = import_request((source,)) if mode is None else import_request((source,), mode)

    review = operations.preview(request, backend.observe(Workspace.MODELS))

    if oversized:
        (blocker,) = review.blockers
        assert "cannot be represented in the model catalog" in blocker
        assert not review.steps
        with pytest.raises(Problem) as refused:
            operations.approve(review, str(uuid4()))
        assert refused.value.reason == Reason.BLOCKED
        assert not backend.jobs.recent()
        assert not Path(str(dict(review.facts)["destination"])).exists()
        assert not models.catalog.list(Kind.MODEL)
        assert not models.catalog.list(Kind.VARIANT)
        assert not models.catalog.list(Kind.ARTIFACT)
        after = {path: (path.stat().st_ino, path.read_bytes()) for path in source.iterdir()}
        assert after == before
    else:
        assert not review.blockers
        receipt = operations.approve(review, str(uuid4()))
        assert isinstance(receipt, Receipt)
        job = backend.run_worker(receipt.job_id, 1)
        assert job.state == JobState.SUCCEEDED, job.progress
        (saved,) = models.catalog.list(Kind.VARIANT)
        assert models.variant(saved.id).tensors == candidate.tensors


@pytest.mark.parametrize("member", ["model.safetensors", "tokenizer.json"])
def test_imported_tabbyapi_refuses_changed_linked_member(tmp_path: Path, member: str) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    source = write_model(tmp_path / "tabby")
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(
        import_request((source,), "symlink"), backend.observe(Workspace.MODELS)
    )
    receipt = operations.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    models = backend.materials(store).models
    (saved,) = models.catalog.list(Kind.VARIANT)
    path = source / member
    before = path.stat()
    with path.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        last_byte = stream.read(1)[0]
        stream.seek(-1, os.SEEK_END)
        stream.write(bytes([last_byte ^ 1]))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    with pytest.raises(Problem) as error:
        models.variant(saved.id)

    assert error.value.reason == Reason.CHANGED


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
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    alternate = tmp_path / "alternate.gguf"
    alternate.hardlink_to(source)
    operations = backend.operations(spawn=lambda *_: None)
    old = queue_import(backend, source, str(uuid4())).job_id
    assert backend.run_worker(old, 1).state == JobState.SUCCEEDED

    request = import_request((alternate,), mode)
    current = operations.preview(request, backend.observe(Workspace.MODELS))

    assert current.blockers == ("Source is already registered; use Copy or Symlink",)
    assert alternate.samefile(source)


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


@pytest.mark.parametrize("mtp_set", [False, True])
def test_import_reconciles_first_move_without_repeating_or_moving_other_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mtp_set: bool
) -> None:
    from llm_recipes.infrastructure.storage import import_library, import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    paths: tuple[Path, ...]
    if mtp_set:
        paths = _write_mtp(tmp_path / "draft", nested=True)
    else:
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
    expected_progress = ["succeeded", *(["unstarted"] * len(paths))]
    assert [step.state for step in recovered.progress] == expected_progress
    assert moved.exists()
    assert not paths[0].exists()
    assert all(path.exists() for path in paths[1:])
    assert not backend.observe(Workspace.MODELS).rows

    verified_stamp = moved.stat()
    queued = operations.resume(recovered.id, recovered.revision)
    completed = backend.run_worker(queued.id, queued.revision)

    assert queued.id == receipt.job_id
    assert completed.state == JobState.SUCCEEDED, completed.progress
    assert moved.stat().st_ctime_ns == verified_stamp.st_ctime_ns
    assert moved.stat().st_ino == verified_stamp.st_ino
    assert not any(path.exists() for path in paths[1:])
    assert len(backend.observe(Workspace.MODELS).rows) == 1


def _reconcile_import_in_fresh_process(backend: Launcher, job: Job) -> Job:
    child = dedent("""\
        import sys
        from pathlib import Path
        from unittest.mock import patch

        from llm_recipes.bootstrap import launcher
        from llm_recipes.infrastructure.database.catalog import Catalog
        from llm_recipes.infrastructure.storage import import_library

        authority, data, job_id, revision = sys.argv[1:]
        backend = launcher(Path(data), True, authority=Path(authority))
        with (
            patch.object(
                import_library, "transfer", side_effect=AssertionError("Repeated transfer")
            ) as transfer,
            patch.object(
                Catalog, "publish", side_effect=AssertionError("Repeated registration")
            ) as publish,
        ):
            backend.operations(spawn=lambda *_: None).reconcile(job_id, int(revision))
        transfer.assert_not_called()
        publish.assert_not_called()
        """)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            child,
            str(backend.store.authority),
            str(backend.store.roots.data),
            job.id,
            str(job.revision),
        ],
        cwd=backend.store.authority.parent,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return backend.jobs.inspect_job(job.id)


@pytest.mark.parametrize("cancel_requested", [False, True])
@pytest.mark.parametrize("probe", ["scope", "job", "evidence"])
def test_import_reconcile_preserves_published_move_when_database_is_temporarily_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_requested: bool, probe: str
) -> None:
    from llm_recipes.infrastructure.database.jobs import Jobs
    from llm_recipes.infrastructure.storage import import_library, import_transfer

    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    ops = backend.operations(spawn=lambda *_: None)
    review = ops.preview(import_request((source,)), backend.observe(Workspace.MODELS))
    receipt = ops.approve(review, str(uuid4()))
    assert isinstance(receipt, Receipt)
    destination = Path(review.steps[0].target)

    def interrupt[**P](effect: Callable[P, object]) -> Callable[P, None]:
        def after_publication(*args: P.args, **kwargs: P.kwargs) -> None:
            effect(*args, **kwargs)
            current = ops.inspect_job(receipt.job_id)
            if cancel_requested:
                backend.jobs.cancel(current.id, current.revision)
            raise SystemExit(1)

        return after_publication

    with monkeypatch.context() as patch:
        patch.setattr(import_library, "transfer", interrupt(import_transfer.transfer))
        with pytest.raises(SystemExit):
            backend.run_worker(receipt.job_id, 1)
    running = ops.inspect_job(receipt.job_id)
    assert "published" in dict(running.progress[0].outputs)
    assert not source.exists()
    published = destination.stat()

    def journal() -> tuple[object, tuple[tuple[str], ...]]:
        with backend.store.read() as db:
            (intent,) = db.execute(
                "SELECT intent FROM steps WHERE job=? AND position=0", (running.id,)
            ).fetchone()
            claims = tuple(
                db.execute("SELECT key FROM claims WHERE job=? ORDER BY key", (running.id,))
            )
        return intent, claims

    before = journal()
    assert before[0]
    assert before[1]
    database = backend.store.path
    hidden = database.with_name(f"{database.name}.unmounted")

    def interrupt_storage[**P, T](read: Callable[P, T]) -> Callable[P, T]:
        def unavailable(*args: P.args, **kwargs: P.kwargs) -> T:
            database.rename(hidden)
            try:
                return read(*args, **kwargs)
            finally:
                hidden.rename(database)

        return unavailable

    transfer = Mock(side_effect=AssertionError("Repeated Move"))
    monkeypatch.setattr(import_library, "transfer", transfer)
    with monkeypatch.context() as patch:
        if probe == "scope":
            library = import_library.ImportLibrary
            patch.setattr(library, "_scope", interrupt_storage(library._scope))
        elif probe == "job":
            patch.setattr(Jobs, "import_job", interrupt_storage(Jobs.import_job))
        else:
            patch.setattr(Jobs, "import_evidence", interrupt_storage(Jobs.import_evidence))
        uncertain = backend.operations().reconcile(running.id, running.revision)

    assert uncertain.state == JobState.UNCERTAIN
    assert uncertain.cancel_requested == cancel_requested
    assert uncertain.progress[0].outputs == running.progress[0].outputs
    assert journal() == before

    recovered = _reconcile_import_in_fresh_process(backend, uncertain)

    assert recovered.progress[0].state == "succeeded"
    assert (
        dict(recovered.progress[0].outputs)["stamp"]
        == dict(running.progress[0].outputs)["published"]
    )
    assert recovered.progress[-1].state == "unstarted"
    assert not backend.observe(Workspace.MODELS).rows
    if cancel_requested:
        assert recovered.state == JobState.CANCELLED
    else:
        assert recovered.state == JobState.BLOCKED
        queued = ops.resume(recovered.id, recovered.revision)
        assert backend.run_worker(queued.id, queued.revision).state == JobState.SUCCEEDED
        assert len(backend.observe(Workspace.MODELS).rows) == 1
    assert not journal()[1]
    assert not source.exists()
    assert os.path.samestat(destination.stat(), published)
    assert destination.stat().st_ctime_ns == published.st_ctime_ns
    transfer.assert_not_called()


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


@pytest.mark.parametrize("cancel_requested", [False, True])
@pytest.mark.parametrize("probe", ["receipt", "catalog"])
@pytest.mark.parametrize("missing", ["database", "authority"])
def test_import_reconcile_preserves_registration_when_storage_is_temporarily_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_requested: bool,
    probe: str,
    missing: str,
) -> None:
    from llm_recipes.infrastructure.database.catalog import Catalog
    from llm_recipes.infrastructure.database.jobs import Jobs

    backend = launcher(None, True, authority=tmp_path / "authority")
    identity = backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    receipt = queue_import(backend, source, str(uuid4()))
    job = backend.jobs.inspect_job(receipt.job_id)
    ops = backend.operations(spawn=lambda *_: None)
    finish = Jobs.finish

    def interrupt_registration[**P](effect: Callable[P, object]) -> Callable[P, object]:
        def interrupted(*args: P.args, **kwargs: P.kwargs) -> object:
            current = ops.inspect_job(job.id)
            if current.progress[-1].state == "running":
                if cancel_requested:
                    backend.jobs.cancel(job.id, current.revision)
                raise SystemExit(1)
            return effect(*args, **kwargs)

        return interrupted

    with monkeypatch.context() as patch:
        patch.setattr(Jobs, "finish", interrupt_registration(finish))
        with pytest.raises(SystemExit):
            backend.run_worker(job.id, job.revision)
    running = ops.inspect_job(job.id)
    (model,) = backend.materials(identity).models.catalog.list(Kind.MODEL)
    registration = dict(running.progress[-1].outputs)
    assert registration["model"] == model.id
    assert registration["proof"]

    def journal() -> tuple[str, tuple[str, ...]]:
        with backend.store.read() as db:
            (intent,) = db.execute(
                "SELECT intent FROM steps WHERE job=? ORDER BY position DESC LIMIT 1", (job.id,)
            ).fetchone()
            claims = tuple(
                key
                for (key,) in db.execute(
                    "SELECT key FROM claims WHERE job=? ORDER BY key", (job.id,)
                )
            )
        assert isinstance(intent, str)
        return intent, claims

    before = journal()
    assert before[0]
    assert before[1]
    path = backend.store.path if missing == "database" else backend.store.authority
    hidden = path.with_name(f"{path.name}.unmounted")

    def interrupt_storage[**P, T](read: Callable[P, T]) -> Callable[P, T]:
        def unavailable(*args: P.args, **kwargs: P.kwargs) -> T:
            path.rename(hidden)
            try:
                return read(*args, **kwargs)
            finally:
                hidden.rename(path)

        return unavailable

    publish = Mock(side_effect=AssertionError("Repeated registration"))
    monkeypatch.setattr(Catalog, "publish", publish)
    with monkeypatch.context() as patch:
        if probe == "receipt":
            patch.setattr(Jobs, "registration", interrupt_storage(Jobs.registration))
        else:
            patch.setattr(Catalog, "get", interrupt_storage(Catalog.get))
        uncertain = backend.operations().reconcile(job.id, running.revision)

    assert uncertain.state == JobState.UNCERTAIN
    assert uncertain.cancel_requested == cancel_requested
    assert uncertain.progress[-1].outputs == running.progress[-1].outputs
    assert journal() == before

    recovered = _reconcile_import_in_fresh_process(backend, uncertain)

    assert recovered.state == JobState.SUCCEEDED
    assert recovered.progress[-1].state == "succeeded"
    assert recovered.progress[-1].outputs == running.progress[-1].outputs
    assert backend.materials(identity).models.catalog.list(Kind.MODEL) == (model,)
    assert journal()[1] == ()
    publish.assert_not_called()


@pytest.mark.parametrize("has_proof", [False, True])
def test_import_reconcile_resets_registration_when_catalog_proves_no_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_proof: bool
) -> None:
    from llm_recipes.infrastructure.database.catalog import Catalog
    from llm_recipes.infrastructure.database.jobs import Jobs

    backend = launcher(None, True, authority=tmp_path / "authority")
    identity = backend.store.initialize()
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    receipt = queue_import(backend, source, str(uuid4()))
    job = backend.jobs.inspect_job(receipt.job_id)
    ops = backend.operations(spawn=lambda *_: None)

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        if has_proof:
            patch.setattr(Catalog, "publish", interrupt)
        else:
            patch.setattr(Jobs, "record_registration", interrupt)
        with pytest.raises(SystemExit):
            backend.run_worker(job.id, job.revision)
    running = ops.inspect_job(job.id)
    assert bool(running.progress[-1].outputs) == has_proof

    recovered = ops.reconcile(job.id, running.revision)

    assert recovered.state == JobState.BLOCKED
    assert recovered.progress[-1].state == "unstarted"
    assert not backend.materials(identity).models.catalog.list(Kind.MODEL)
    queued = ops.resume(job.id, recovered.revision)
    assert backend.run_worker(job.id, queued.revision).state == JobState.SUCCEEDED
    assert len(backend.materials(identity).models.catalog.list(Kind.MODEL)) == 1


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
