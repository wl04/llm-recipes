from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.models import Scan, Variant
from llm_recipes.application.models.registration import Models, selection_key
from llm_recipes.application.profiles.ranking import compare
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from tests.adapters.strata.fixture import gguf
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf as other_gguf


def _register(app: Launcher, source: Path, *variants: Variant) -> None:
    keys = canonical(sorted(selection_key(variant) for variant in variants))
    request = Request("models.add", str(source), (("variants", keys),))
    job = approve(app, preview(app, request), variants[-1].files[0].name)
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED


def test_compare_keeps_valid_rank_when_explicit_external_selection_changes(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    source = tmp_path / "selected.gguf"
    source.write_bytes(gguf())
    workspace = app.editor()
    (variant,) = workspace.materials.models.inspect(source).variants
    _register(app, source, variant)
    choices = workspace.choices("model")
    source.write_bytes(other_gguf("different"))

    valid, stale = compare(workspace, profile.draft, choices)

    assert valid.key == profile.draft.model
    assert valid.state.startswith("Rank 1")
    assert stale.key == choices[1].key
    assert stale.state.startswith("Unranked")
    assert "changed" in stale.summary


@pytest.fixture
def overlapping(tmp_path: Path) -> tuple[Models, str, Variant]:
    app = launcher(
        None, True, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    models = app.materials(app.store.initialize()).models
    root = tmp_path / "weights"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / name).write_bytes(other_gguf(name))
    shared, second, third = models.inspect(root).variants
    _register(app, root, shared, second)
    _register(app, root, shared, third)
    (key,) = (v.id for v in models.catalog.list(Kind.VARIANT) if v.label == "a")
    return models, key, shared


def test_variant_uses_other_exact_selection_when_first_parent_drifted(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, shared = overlapping
    first, _ = models.catalog.consumers(key)
    _, scan = models.inspect_model(first.id)
    (sibling,) = (candidate for candidate in scan.variants if candidate != shared)
    Path(sibling.files[0].path).write_bytes(other_gguf("changed"))

    assert models.variant(key) == shared
    with pytest.raises(Problem) as stale:
        models.inspect_model(first.id)
    assert stale.value.reason == Reason.CHANGED


def test_variant_reports_requested_key_when_no_exact_selection_remains(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, shared = overlapping
    root = Path(shared.files[0].path).parent
    for name in ("b", "c"):
        (root / name).write_bytes(other_gguf("changed"))

    with pytest.raises(Problem) as stale:
        models.variant(key)

    assert stale.value.reason == Reason.CHANGED
    assert stale.value.resource == key


def test_variant_propagates_changed_authority_despite_another_exact_selection(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, _ = overlapping
    error = Problem(Reason.CHANGED, "Store authority changed")

    def fail(_source: Path) -> Scan:
        raise error

    with pytest.raises(Problem) as failure:
        replace(models, inspect=fail).variant(key)

    assert failure.value is error
