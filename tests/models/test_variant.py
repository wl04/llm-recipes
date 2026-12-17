from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.models import Variant
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.profiles.ranking import compare
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.adapters.strata.fixture import gguf
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf as other_gguf
from tests.models.import_fixture import cached_manifest, queue_import


def test_compare_keeps_valid_rank_when_imported_source_changes(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    source = tmp_path / "selected.gguf"
    source.write_bytes(gguf())
    receipt = queue_import(app, source, "register-selected")
    assert app.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    workspace = app.editor()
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
    app = launcher(None, True, authority=tmp_path / "authority")
    models = app.materials(app.store.initialize()).models
    first = cached_manifest(app, tmp_path / "first.json", {n: other_gguf(n) for n in ("a", "b")})
    second = cached_manifest(app, tmp_path / "second.json", {n: other_gguf(n) for n in ("a", "c")})
    for manifest in (first, second):
        request = Request("models.acquire", str(manifest))
        job = approve(app, preview(app, request), manifest.name)
        assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    (key,) = (v.id for v in models.catalog.list(Kind.VARIANT) if v.label == "a")
    return models, key, models.variant(key)


def test_variant_uses_other_pin_set_when_first_parent_loses_a_file(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, shared = overlapping
    first, _ = models.catalog.consumers(key)
    _, scan = models.inspect_model(first.id)
    (sibling,) = (candidate for candidate in scan.variants if candidate != shared)
    Path(sibling.files[0].path).unlink()

    assert models.variant(key) == shared
    with pytest.raises(Problem) as stale:
        models.inspect_model(first.id)
    assert stale.value.reason == Reason.MISSING


def test_variant_reports_missing_file_when_no_parent_is_available(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, shared = overlapping
    Path(shared.files[0].path).unlink()

    with pytest.raises(Problem) as stale:
        models.variant(key)

    assert stale.value.reason == Reason.MISSING
    assert stale.value.resource == "a"


def test_variant_propagates_authority_failure_when_observing_pin_sets(
    overlapping: tuple[Models, str, Variant],
) -> None:
    models, key, _ = overlapping
    error = Problem(Reason.CHANGED, "Store authority changed")

    def fail(_file: PinnedFile) -> bool:
        raise error

    with pytest.raises(Problem) as failure:
        replace(models, available=fail).variant(key)

    assert failure.value is error
