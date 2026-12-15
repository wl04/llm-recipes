import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.models import ModelFile
from llm_recipes.application.models.registration import Models
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Step, canonical, digest
from llm_recipes.infrastructure.storage.blobs import Blobs
from tests.models.fixtures import gguf, split_gguf


@dataclass
class Copy:
    models: Models
    blobs: Blobs
    stages: dict[str, tuple[int, int]]

    def competing_blob(self, step: Step, source: Path) -> Path:
        self.blobs.directory.mkdir(mode=0o700)
        target = self.blobs.directory / step.target
        target.write_bytes(source.read_bytes())
        target.chmod(0o600)
        return target


@pytest.fixture
def local(tmp_path: Path) -> Copy:
    app = launcher(None, True, authority=tmp_path / "fixed")
    store = app.store.initialize()
    blobs = Blobs(
        app.store.roots.data, app.store.identity, store, lambda *_: pytest.fail("network")
    )
    stages: dict[str, tuple[int, int]] = {}
    registrations: dict[str, tuple[str, str]] = {}

    def publish(file: ModelFile, intent: str, recover: bool) -> tuple[ModelFile, bool]:
        def stage(device: int, inode: int) -> None:
            stages[intent] = device, inode

        if not recover:
            blobs.copy(file, cancelled=lambda: False, staging=stage)
        expected = stages.get(intent)
        verified = blobs.inspect(file, expected, reconcile=recover)
        return verified, expected == (verified.device, verified.inode)

    def record(intent: str, _step: Step, model: str, proof: str) -> None:
        registrations[intent] = model, proof

    models = replace(
        app.materials(store).models,
        copy_blob=publish,
        record_registration=record,
        registration=registrations.__getitem__,
    )
    return Copy(models, blobs, stages)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "file.gguf"
    path.write_bytes(gguf("tiny"))
    return path


def test_copy_publishes_only_selected_shards_and_survives_source_loss(
    local: Copy, tmp_path: Path
) -> None:
    root = tmp_path / "weights"
    root.mkdir()
    (root / "other").write_bytes(gguf("other"))
    (root / "a").write_bytes(split_gguf(0))
    (root / "b").write_bytes(split_gguf(1))
    _, split = local.models.inspect(root).variants
    selected = (digest(asdict(split)),)
    review = local.models.preview(root, True, acquire=False, selected=selected, copy=True)
    review.require(local.models.store, review.digest)
    assert review.operation == "models.copy"
    assert dict(review.facts)["ownership"] == "managed storage"
    assert dict(review.facts)["request"] == canonical({"variants": canonical(selected)})
    assert [s.kind for s in review.steps] == ["copy", "copy", "register-cache"]
    assert all("network" not in s.access for s in review.steps)
    assert not local.blobs.directory.exists()

    for step, file in zip(review.steps[:-1], split.files, strict=True):
        assert (step.size, step.target) == (file.size, file.sha256)
        assert "blob:" + file.sha256 in review.claims
        assert f"file:{file.device}:{file.inode}" in review.claims
        assert dict(step.inputs)["file"] == canonical(asdict(file))
        receipt = local.models.perform(step, step.target)
        assert dict(receipt)["reused"] is False
        artifact = local.models.catalog.get(str(dict(receipt)["artifact"]))
        assert artifact.ownership
        assert json.loads(artifact.ownership)["intent"] == file.sha256
        assert local.models.perform(step, step.target, recover=True) == receipt
        assert Path(file.path).stat().st_ctime_ns == file.changed_ns
        assert not Path(file.path).samefile(local.blobs.directory / file.sha256)
    final = review.steps[-1]
    registration = local.models.perform(final, "register")
    root.rename(tmp_path / "moved")

    assert local.models.perform(final, "register", recover=True) == registration
    (model,) = local.models.catalog.list(Kind.MODEL)
    proof, scan = local.models.inspect_model(model.id)
    assert proof == digest(asdict(scan))
    (variant,) = local.models.catalog.list(Kind.VARIANT)
    assert local.models.variant(variant.id) == scan.variants[0]
    assert scan.variants[0].architecture == "qwen4exp"
    assert len(local.models.catalog.list(Kind.ARTIFACT)) == 2


def test_copy_reuses_competing_content_without_adopting_it(local: Copy, source: Path) -> None:
    step, register = local.models.preview(source, False, acquire=False, copy=True).steps
    target = local.competing_blob(step, source)
    before = target.stat()

    receipt = local.models.perform(step, "copy")
    local.models.perform(register, "register")

    assert dict(receipt)["reused"] is True
    assert not local.stages
    (artifact,) = local.models.catalog.list(Kind.ARTIFACT)
    assert artifact.ownership is None
    assert target.stat().st_ctime_ns == before.st_ctime_ns
    assert local.models.preview(source, True, acquire=False, copy=True).steps == (register,)
    target.write_bytes(gguf("changed"))
    with pytest.raises(Problem) as caught:
        local.models.preview(source, True, acquire=False, copy=True)
    assert caught.value.reason == Reason.CHANGED


@pytest.mark.parametrize("mutation", ["replace", "write", "link"])
def test_copy_refuses_changed_source_even_on_cache_hit(
    local: Copy, source: Path, mutation: str
) -> None:
    step, register = local.models.preview(source, True, acquire=False, copy=True).steps
    local.competing_blob(step, source)
    if mutation == "replace":
        source.rename(source.with_suffix(".old"))
        source.write_bytes(gguf("tiny"))
    elif mutation == "write":
        source.write_bytes(gguf("changed"))
    else:
        other = source.with_suffix(".old")
        source.rename(other)
        source.symlink_to(other)

    with pytest.raises(Problem) as changed:
        local.models.perform(step, "copy")
    with pytest.raises(Problem) as refused:
        local.models.perform(register, "register")

    assert changed.value.reason == Reason.CHANGED
    assert refused.value.reason == Reason.FAILED
    assert not local.stages
    assert not local.models.catalog.list(Kind.MODEL)


def test_copy_rejects_source_changed_at_staging_without_linking(local: Copy, source: Path) -> None:
    (file,) = local.models.inspect(source).variants[0].files

    def change_source(_device: int, _inode: int) -> None:
        source.write_bytes(gguf("changed"))

    with pytest.raises(Problem) as caught:
        local.blobs.copy(file, cancelled=lambda: False, staging=change_source)

    assert caught.value.reason == Reason.CHANGED
    assert not (local.blobs.directory / file.sha256).exists()
    assert source.read_bytes() == gguf("changed")


def test_copy_recovers_only_matching_stage_after_link_gap(
    local: Copy, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    step, _ = local.models.preview(source, True, acquire=False, copy=True).steps
    partial = local.blobs.directory / (step.target + ".part")

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        with pytest.raises(Problem) as caught:
            local.models.perform(step, "copy")
    assert caught.value.reason == Reason.UNCERTAIN
    assert partial.stat().st_nlink == 2
    source.unlink()
    local.stages["foreign"] = (0, 1)
    with pytest.raises(Problem) as mismatch:
        local.models.perform(step, "foreign", recover=True)
    assert mismatch.value.reason == Reason.CHANGED
    assert partial.exists()
    assert not local.models.catalog.list(Kind.ARTIFACT)

    receipt = local.models.perform(step, "copy", recover=True)

    assert not partial.exists()
    assert dict(receipt)["reused"] is False
    (artifact,) = local.models.catalog.list(Kind.ARTIFACT)
    assert artifact.ownership
    assert json.loads(artifact.ownership)["intent"] == "copy"


def test_preview_blocks_duplicate_destinations_and_rejects_source_aliases(
    local: Copy, source: Path
) -> None:
    folder = source.parent / "duplicates"
    folder.mkdir()
    source = source.rename(folder / "first")
    duplicate = folder / "second"
    duplicate.write_bytes(source.read_bytes())

    review = local.models.preview(folder, True, acquire=False, copy=True)

    assert any("duplicate" in blocker.lower() for blocker in review.blockers)
    assert dict(review.facts)["duplicate_bytes"] == source.stat().st_size
    duplicate.unlink()
    duplicate.hardlink_to(source)
    with pytest.raises(Problem) as caught:
        local.models.preview(folder, True, acquire=False, copy=True)
    assert caught.value.reason == Reason.INVALID


def test_preview_rejects_copy_onto_source_in_blob_directory(local: Copy, source: Path) -> None:
    step, _ = local.models.preview(source, True, acquire=False, copy=True).steps
    target = local.competing_blob(step, source)

    with pytest.raises(Problem) as caught:
        local.models.preview(target, True, acquire=False, copy=True)

    assert caught.value.reason == Reason.CHANGED
    assert target.read_bytes() == gguf("tiny")


def test_copy_rejects_untrusted_pins_before_opening_storage(local: Copy, source: Path) -> None:
    step, _ = local.models.preview(source, True, acquire=False, copy=True).steps
    file = json.loads(str(dict(step.inputs)["file"]))
    for field, value in [
        ("sha256", "../bad"),
        ("size", True),
        ("path", "relative"),
        ("ownership", "managed"),
    ]:
        raw = canonical({**file, field: value})
        with pytest.raises(Problem):
            local.models.perform(replace(step, inputs=(("file", raw),)), "copy")
    with pytest.raises(Problem):
        local.models.perform(replace(step, size=0), "copy")
    with pytest.raises(Problem):
        local.models.perform(replace(step, target="0" * 64), "copy")

    assert not local.blobs.directory.exists()


def test_copy_preserves_unknown_partial_and_refuses_wrong_authority(
    local: Copy, source: Path
) -> None:
    (file,) = local.models.inspect(source).variants[0].files
    local.blobs.directory.mkdir(mode=0o700)
    partial = local.blobs.directory / (file.sha256 + ".part")
    partial.write_bytes(b"other")
    partial.chmod(0o600)

    for blobs in (local.blobs, replace(local.blobs, identity=lambda: "other")):
        with pytest.raises(Problem) as caught:
            blobs.copy(file, cancelled=lambda: False, staging=lambda *_: pytest.fail("unapproved"))
        assert caught.value.reason == Reason.CHANGED

    assert partial.read_bytes() == b"other"
    assert source.read_bytes() == gguf("tiny")


def test_copy_stops_before_publication_when_cancelled(local: Copy, source: Path) -> None:
    (file,) = local.models.inspect(source).variants[0].files

    with pytest.raises(Problem) as caught:
        local.blobs.copy(file, cancelled=lambda: True, staging=lambda *_: pytest.fail("cancelled"))

    assert caught.value.reason == Reason.BLOCKED
    assert not (local.blobs.directory / file.sha256).exists()
    assert source.read_bytes() == gguf("tiny")
