from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState
from llm_recipes.application.materials import Materials
from llm_recipes.application.models.importing import Members
from llm_recipes.application.models.naming import Discovery
from llm_recipes.application.profiles.ranking import compare
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.adapters.strata.fixture import TENSORS, gguf
from tests.instances.external import DEVICE, External
from tests.instances.test_prepare import selected
from tests.models.fixtures import gguf as other_gguf
from tests.models.import_fixture import queue_import


def _register(app: Launcher, path: Path, content: bytes) -> None:
    path.write_bytes(content)
    job = queue_import(app, path, f"add-{path.name}").job_id
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED


def test_compare_ranks_lower_staging_first_without_switching_or_starting_work(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    larger = (*TENSORS[:-1], ("output.weight", 1, (4, 4)), TENSORS[-1])
    _register(app, tmp_path / "large.gguf", gguf(tensors=larger))
    _register(app, tmp_path / "foreign.gguf", other_gguf("foreign"))
    workspace = app.editor()
    choices = workspace.choices("model")
    foreign, large, small = choices
    draft = replace(profile.draft, model=large.key)
    jobs = app.jobs.recent()

    rows = compare(workspace, draft, choices)

    assert [(r.key, r.label, r.revision) for r in rows] == [
        (r.key, r.label, r.revision) for r in (small, large, foreign)
    ]
    assert rows[0].state.startswith("Rank 1")
    assert rows[1].state.startswith("Rank 2")
    assert "compatible" in rows[0].state
    assert "fits" in rows[0].summary.lower()
    assert "peak staging" in rows[0].summary
    assert rows[2].state.startswith("Unranked")
    assert "unsupported" in rows[2].state
    assert "architecture" in rows[2].summary
    assert draft.model == large.key
    assert workspace.choices("model") == choices
    assert workspace.profiles.get(profile.id) == profile
    assert app.jobs.recent() == jobs
    assert not run.effects


def test_compare_preserves_registrations_with_identical_assessment_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile = selected(tmp_path, External())
    second = tmp_path / "second"
    second.mkdir()
    _register(app, second / "model.gguf", gguf())
    workspace = app.editor()
    choices = workspace.choices("model")
    assert len(choices) == 2
    verified = workspace.materials.variant(profile.draft.model)
    monkeypatch.setattr(Materials, "variant", lambda self, key: verified)

    rows = compare(workspace, profile.draft, choices)

    assert [row.key for row in rows] == [choice.key for choice in choices]
    assert all(row.state.startswith("Rank ") for row in rows)


def test_compare_recalculates_capacity_for_explicit_context_and_observed_device(
    tmp_path: Path,
) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    gpu = replace(DEVICE, vram_bytes=2114 << 20)
    limited = replace(workspace, profiles=replace(workspace.profiles, devices=lambda: (gpu,)))
    choices = limited.choices("model")
    short = replace(profile.draft, settings=(("context", 1024),))

    (warning,) = compare(limited, profile.draft, choices)
    (fits,) = compare(limited, short, choices)

    assert warning.state.startswith("Unranked")
    assert "compatible" in warning.state
    assert "exceeds" in warning.summary
    assert fits.state.startswith("Rank 1")


def test_compare_distinguishes_missing_projector_from_incompatible_selection(
    tmp_path: Path,
) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    choices = workspace.choices("model")
    missing = replace(profile.draft, settings=(("vision", True),))
    wrong = replace(missing, assets=(("projector", profile.draft.model),))

    (unknown,) = compare(workspace, missing, choices)
    (unsupported,) = compare(workspace, wrong, choices)

    assert unknown.state.startswith("Unranked")
    assert "unknown" in unknown.state
    assert unsupported.state.startswith("Unranked")
    assert "unsupported" in unsupported.state
    assert "projector" in unknown.summary
    assert "projector" in unsupported.summary


def test_compare_keeps_missing_and_changed_sources_without_excluding_valid_rows(
    tmp_path: Path,
) -> None:
    app, profile = selected(tmp_path, External())
    missing, changed = tmp_path / "a.gguf", tmp_path / "b.gguf"
    _register(app, missing, gguf())
    _register(app, changed, gguf())
    workspace = app.editor()
    choices = workspace.choices("model")
    missing.unlink()
    changed.write_bytes(other_gguf("different"))

    valid, absent, stale = compare(workspace, profile.draft, choices)

    assert valid.key == profile.draft.model
    assert valid.state.startswith("Rank 1")
    assert absent.key == choices[0].key
    assert "Import file unavailable" in absent.summary
    assert stale.key == choices[1].key
    assert "changed" in stale.summary
    assert all(
        row.state.startswith("Unranked") and "unknown" in row.state for row in (absent, stale)
    )


def test_compare_refuses_stale_choices_when_another_variant_is_registered(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    choices = workspace.choices("model")
    _register(app, tmp_path / "second.gguf", gguf())

    with pytest.raises(Problem) as failure:
        compare(workspace, profile.draft, choices)

    assert failure.value.reason == Reason.CHANGED


@pytest.mark.parametrize("drift", ["catalog", "device", "memory"])
def test_compare_discards_estimates_when_observations_change_during_inspection(
    tmp_path: Path, drift: str
) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    choices = workspace.choices("model")
    models = workspace.materials.models
    gpu, memory = DEVICE, 64 << 30

    def inspect(path: Path, members: Members) -> Discovery:
        nonlocal gpu, memory
        if drift == "catalog":
            (record,) = models.catalog.list(Kind.VARIANT)
            models.catalog.publish((replace(record, id="another"),))
        elif drift == "device":
            gpu = replace(gpu, unique_id=43)
        else:
            memory = 32 << 30
        return models.read_import(path, members)

    observing = replace(
        workspace,
        profiles=replace(workspace.profiles, devices=lambda: (gpu,)),
        memory=lambda: memory,
        materials=replace(workspace.materials, models=replace(models, read_import=inspect)),
    )

    with pytest.raises(Problem) as failure:
        compare(observing, profile.draft, choices)

    assert failure.value.reason == Reason.CHANGED


def test_compare_refuses_an_assessment_for_another_device_with_same_claim(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    draft = profile.draft
    inputs = workspace.materials.inputs(
        draft.model, draft.release, (replace(DEVICE, unique_id=43),)
    )
    plan = strata.resolve(inputs, host_bytes=64 << 30, served_id=draft.served_id)
    adapter = replace(workspace.adapter(inputs.bundle), resolve=lambda *_: plan)
    mismatched = replace(workspace, adapter=lambda _: adapter)

    with pytest.raises(Problem) as failure:
        compare(mismatched, draft, workspace.choices("model"))

    assert failure.value.reason == Reason.CHANGED


@pytest.mark.parametrize("reason", [Reason.CHANGED, Reason.FAILED, Reason.CONFLICT])
def test_compare_propagates_store_failures_without_presenting_them_as_incompatibility(
    tmp_path: Path, reason: Reason
) -> None:
    app, profile = selected(tmp_path, External())
    workspace = app.editor()
    error = Problem(reason, "Resource store failure")

    def fail(path: Path, members: Members) -> Discovery:
        raise error

    models = replace(workspace.materials.models, read_import=fail)
    broken = replace(workspace, materials=replace(workspace.materials, models=models))

    with pytest.raises(Problem) as failure:
        compare(broken, profile.draft, workspace.choices("model"))

    assert failure.value is error
