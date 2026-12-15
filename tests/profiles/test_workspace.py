from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Request
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf


def test_welcome_requires_authoritative_empty_inventory_before_showing_hardware(
    tmp_path: Path,
) -> None:
    run = External()
    app = launcher(None, True, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run)
    with pytest.raises(Problem):
        app.editor()
    assert not app.store.registration.exists()
    store = app.store.initialize()
    service = app.editor()
    file = tmp_path / "model.gguf"
    file.write_bytes(gguf("test"))

    welcome = service.welcome()
    approve(app, preview(app, Request("models.add", str(file))), "registered")

    assert welcome
    assert welcome.store == store
    assert welcome.devices == (DEVICE,)
    assert welcome.memory == 64 << 30
    assert welcome.free is not None
    assert welcome.free > 0
    assert service.welcome() is None
    assert not run.effects


def test_estimate_tracks_context_and_conversion_without_mutating_profile_or_contacting_docker(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    service = app.editor()
    jobs = app.jobs.recent()
    before = service.inspect(profile.draft, profile)
    draft = replace(profile.draft, settings=(("context", 2048),))

    estimate = service.inspect(draft, profile, cached=before.inputs)

    assert before.plan.argv[3] == "8192"
    assert estimate.plan.argv[3] == "2048"
    assert estimate.plan.assessment.estimate != before.plan.assessment.estimate
    assert estimate.restart
    assert estimate.verification
    assert not estimate.preparation
    assert not before.restart
    assert service.profiles.get(profile.id) == profile
    assert app.jobs.recent() == jobs
    assert not run.effects


def test_edit_refuses_implicit_gpu_replacement_even_if_the_claim_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    replacement = replace(DEVICE, unique_id=270)
    monkeypatch.setattr(Hardware, "gpus", lambda _host: (replacement,))

    with pytest.raises(Problem) as changed:
        backend.profiles().edit(profile.id, 1, profile.draft)

    assert changed.value.reason == Reason.CHANGED
    assert backend.profiles().get(profile.id) == profile


def test_preset_binds_selection_and_preserves_explicit_context_override(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    service = app.editor()
    draft = replace(profile.draft, settings=(("context", 4096),))

    suggestion = service.inspect(draft).preset

    assert suggestion
    assert dict(suggestion.effective)["context"] == 4096
    assert [(change.key, change.suggested, change.value) for change in suggestion.differences] == [
        ("context", 2048, 4096)
    ]
    default = service.inspect(profile.draft).plan.assessment.configuration
    assert dict(default.effective)["context"] == 8192


def test_profile_files_preserve_partial_matches_and_reject_stale_export(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    service = app.editor()
    file = tmp_path / "project.json"
    service.export(profile.id, profile.revision, file)
    app.profiles().edit(profile.id, 1, replace(profile.draft, port=6000))

    imported = service.load(file)
    with pytest.raises(Problem) as error:
        service.export(profile.id, 1, tmp_path / "other.json")

    assert imported.blockers == ("Profile name in use",)
    assert imported.device_revision == str(DEVICE.unique_id)
    assert dict(imported.matches) == {
        "device": DEVICE.claim,
        "model": profile.draft.model,
        "release": profile.draft.release,
    }
    assert error.value.reason == Reason.CHANGED
    assert not (tmp_path / "other.json").exists()
    assert len(service.profiles.catalog.list(Kind.PROFILE)) == 1
    assert str(tmp_path) not in file.read_text()
    assert (file.stat().st_mode & 0o777) == 0o600


def test_export_refuses_launcher_data_as_an_output_directory(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    output = app.store.roots.data / "owned.json"

    with pytest.raises(Problem):
        app.editor().export(profile.id, 1, output)

    assert not output.exists()
