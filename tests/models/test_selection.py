from dataclasses import asdict, replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.models import Scan
from llm_recipes.application.models import registration as registration
from llm_recipes.application.models.registration import Models
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical, digest
from tests.models.fixtures import gguf, split_gguf


@pytest.fixture
def models(tmp_path: Path) -> Models:
    app = launcher(None, True, authority=tmp_path / "fixed")
    models = app.materials(app.store.initialize()).models
    receipts: dict[str, tuple[str, str]] = {}

    def record(intent: str, _step: object, key: str, proof: str) -> None:
        receipts[intent] = key, proof

    return replace(models, record_registration=record, registration=receipts.__getitem__)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "weights"
    root.mkdir()
    (root / "first").write_bytes(gguf("first"))
    (root / "second").write_bytes(gguf("second"))
    return root


def test_preview_binds_only_selected_files_with_canonical_request(
    models: Models, source: Path
) -> None:
    first, second = models.inspect(source).variants
    key = digest(asdict(second))

    review = models.preview(source, True, acquire=False, selected=(key,))

    assert registration.selection_key(second) == key
    assert review.operation == "models.add"
    assert dict(review.facts)["request"] == canonical({"variants": canonical([key])})
    assert dict(review.facts)["ownership"] == "external"
    assert dict(review.facts)["variants"] == 1
    assert review.warnings
    (step,) = review.steps
    (file,) = second.files
    assert step.size == file.size
    assert review.claims == (f"file:{file.device}:{file.inode}",)
    assert dict(step.inputs)["files"] == canonical([asdict(file)])
    assert dict(step.inputs)["proof"] == digest(asdict(Scan(str(source), (second,), 0)))
    assert first.files[0].name not in str(dict(review.facts)["candidates"])


def test_preview_orders_request_and_counts_only_selected_duplicates(
    models: Models, source: Path
) -> None:
    (source / "third").write_bytes(gguf("first"))
    first, _, third = models.inspect(source).variants
    keys = (digest(asdict(first)), digest(asdict(third)))

    review = models.preview(source, False, acquire=False, selected=keys)

    assert review == models.preview(source, False, acquire=False, selected=keys[::-1])
    assert dict(review.facts)["request"] == canonical({"variants": canonical(sorted(keys))})
    assert dict(review.facts)["duplicate_bytes"] == len(gguf("first"))
    assert (
        dict(models.preview(source, False, acquire=False, selected=keys[:1]).facts)[
            "duplicate_bytes"
        ]
        == 0
    )
    assert "request" not in dict(models.preview(source, False, acquire=False).facts)


@pytest.mark.parametrize("key", ["", "a", "A" * 64, "0" * 64])
def test_preview_rejects_invalid_or_absent_selection(
    models: Models, source: Path, key: str
) -> None:
    with pytest.raises(Problem) as caught:
        models.preview(source, True, acquire=False, selected=(key,))

    assert caught.value.reason == (Reason.CHANGED if key == "0" * 64 else Reason.INVALID)


def test_preview_rejects_duplicate_and_remote_selection(models: Models, source: Path) -> None:
    key = digest(asdict(models.inspect(source).variants[0]))

    with pytest.raises(Problem) as duplicate:
        models.preview(source, True, acquire=False, selected=(key, key))
    with pytest.raises(Problem) as remote:
        models.preview(source, True, acquire=True, selected=(key,))
    with pytest.raises(Problem) as copy:
        models.preview(source, True, acquire=True, copy=True)

    assert duplicate.value.reason == remote.value.reason == copy.value.reason == Reason.INVALID


def test_perform_registers_only_complete_selection_despite_unrelated_missing_shard(
    models: Models, source: Path
) -> None:
    (source / "part").write_bytes(split_gguf(0))
    first, _ = models.inspect(source).variants
    key = digest(asdict(first))
    assert models.preview(source, True, acquire=False).blockers
    review = models.preview(source, True, acquire=False, selected=(key,))
    assert not review.blockers
    assert any("Missing GGUF" in warning for warning in review.warnings)
    (source / "second").write_bytes(gguf("unrelated"))

    receipt = models.perform(review.steps[0], "intent")

    assert models.perform(review.steps[0], "intent", recover=True) == receipt
    (model,) = models.catalog.list(Kind.MODEL)
    (variant,) = models.catalog.list(Kind.VARIANT)
    (artifact,) = models.catalog.list(Kind.ARTIFACT)
    assert artifact.ownership is None
    assert models.variant(variant.id) == first
    proof, scan = models.inspect_model(model.id)
    assert proof == digest(asdict(scan))
    assert scan.variants == (first,)
    (source / "first").write_bytes(gguf("changed"))
    with pytest.raises(Problem) as changed:
        models.variant(variant.id)
    assert changed.value.reason == Reason.CHANGED


def test_perform_refuses_drift_without_falling_back_to_all(models: Models, source: Path) -> None:
    key = digest(asdict(models.inspect(source).variants[0]))
    (step,) = models.preview(source, False, acquire=False, selected=(key,)).steps
    (source / "first").unlink()

    with pytest.raises(Problem) as caught:
        models.perform(step, "intent")

    assert caught.value.reason == Reason.FAILED
    assert not models.catalog.list(Kind.MODEL)


def test_perform_rejects_empty_explicit_selection_even_when_all_were_selected(
    models: Models, source: Path
) -> None:
    keys = tuple(digest(asdict(v)) for v in models.inspect(source).variants)
    (step,) = models.preview(source, False, acquire=False, selected=keys).steps
    inputs = {**dict(step.inputs), "variants": "[]"}

    with pytest.raises(Problem):
        models.perform(replace(step, inputs=tuple(inputs.items())), "intent")

    assert not models.catalog.list(Kind.MODEL)
