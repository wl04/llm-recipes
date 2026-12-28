from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Receipt, Workspace
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.models.local import selection_key
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Review
from tests.models.fixtures import gguf


@pytest.fixture
def app(tmp_path: Path) -> Launcher:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    return backend


def _preview(app: Launcher, *paths: Path, mode: str = "copy", selected: str = "") -> Review:
    request = import_request(paths, mode, name="Summit", selected=selected)
    return app.operations().preview(request, app.observe(Workspace.MODELS))


def _complete(app: Launcher, review: Review) -> Job:
    receipt = app.operations(spawn=lambda *_: None).approve(review, "first-import")
    assert isinstance(receipt, Receipt)
    job = app.run_worker(receipt.job_id, 1)
    assert job.state == JobState.SUCCEEDED, job.progress
    return job


@pytest.mark.parametrize("mode", ["copy", "symlink", "hard-link"])
def test_preview_identifies_current_model_when_imported_shards_are_selected_again(
    app: Launcher, tmp_path: Path, mode: str
) -> None:
    folder = tmp_path / "incoming"
    folder.mkdir()
    shards = tuple(folder / f"summit-{i + 1:05}-of-00002.gguf" for i in range(2))
    for i, shard in enumerate(shards):
        shard.write_bytes(gguf("tiny", shard=i, count=2, tensor=f"weight.{i}"))
    job = _complete(app, _preview(app, folder, mode=mode))
    models = app.editor().materials.models
    (model,) = models.catalog.list(Kind.MODEL)
    models.rename(model.id, "Renamed", expected=model.fingerprint)
    reopened = launcher(None, True, authority=tmp_path / "authority")

    repeat = _preview(reopened, *shards)

    assert dict(repeat.facts)["duplicate_model"] == "Renamed"
    assert repeat.blockers == ("Renamed is already in Models.",)
    assert not repeat.steps
    assert reopened.jobs.history() == (job,)


def test_preview_refuses_changed_source_when_one_copied_shard_was_replaced(
    app: Launcher, tmp_path: Path
) -> None:
    shards = tuple(tmp_path / f"summit-{i + 1:05}-of-00002.gguf" for i in range(2))
    for i, shard in enumerate(shards):
        shard.write_bytes(gguf("tiny", shard=i, count=2, tensor=f"weight.{i}"))
    _complete(app, _preview(app, *shards))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(shards[1].read_bytes())
    replacement.replace(shards[1])

    review = _preview(app, *shards)

    assert "duplicate_model" not in dict(review.facts)
    assert not review.steps
    assert "source changed" in review.blockers[0].lower()


@pytest.mark.parametrize("condition", ["occupied", "changed-destination", "cleared-history"])
def test_preview_refuses_unverified_destination_when_import_evidence_is_incomplete(
    app: Launcher, tmp_path: Path, condition: str
) -> None:
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    initial = _preview(app, source)
    target = Path(initial.steps[0].target)
    if condition == "occupied":
        target.parent.mkdir(parents=True)
        target.write_bytes(source.read_bytes())
    else:
        job = _complete(app, initial)
        if condition == "changed-destination":
            target.write_bytes(b"changed")
        else:
            app.jobs.clear(job.id, job.revision)
    before = target.read_bytes()

    review = _preview(app, source)

    assert "duplicate_model" not in dict(review.facts)
    assert review.blockers
    assert not review.steps
    assert target.read_bytes() == before


def test_preview_refuses_unverified_directory_when_another_link_points_to_the_source(
    app: Launcher, tmp_path: Path
) -> None:
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    initial = _preview(app, source, mode="symlink")
    _complete(app, initial)
    target = Path(initial.steps[0].target)
    target.parent.rename(tmp_path / "original")
    target.parent.mkdir(mode=0o700)
    target.symlink_to(source)

    review = _preview(app, source)

    assert "duplicate_model" not in dict(review.facts)
    assert review.blockers
    assert not review.steps


def test_preview_allows_other_variant_when_names_match(app: Launcher, tmp_path: Path) -> None:
    folder = tmp_path / "incoming"
    folder.mkdir()
    for name in ("alpha", "beta"):
        (folder / f"{name}.gguf").write_bytes(gguf(name))
    discovery = app.editor().materials.models.discover_import((folder,))
    first, second = map(selection_key, discovery.scan.variants)
    _complete(app, _preview(app, folder, selected=first))

    review = _preview(app, folder, selected=second)

    assert "duplicate_model" not in dict(review.facts)
    assert review.steps
    assert not review.blockers


def test_approve_returns_duplicate_without_admission_when_another_import_finished(
    app: Launcher, tmp_path: Path
) -> None:
    source = tmp_path / "summit.gguf"
    source.write_bytes(gguf("tiny"))
    review = _preview(app, source)
    job = _complete(app, review)

    result = app.operations(spawn=lambda *_: pytest.fail("Unexpected worker")).approve(
        review, "repeat-import"
    )

    assert isinstance(result, Review)
    assert dict(result.facts)["duplicate_model"] == "Summit"
    assert result.blockers
    assert not result.steps
    assert app.jobs.inspect_submission("repeat-import") is None
    assert app.jobs.history() == (job,)
