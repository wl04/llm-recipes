from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical
from tests.instances.test_cli import call
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf, split_gguf


def sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Launcher, Path]:
    app = launcher(None, True, authority=tmp_path / "authority")
    app.store.initialize()
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    directory = tmp_path / "models"
    directory.mkdir()
    for name in ("first", "second", "third"):
        (directory / f"{name}.gguf").write_bytes(gguf(name))
    return app, directory


@pytest.mark.parametrize("operation", ["add", "copy"])
def test_register_retains_exact_selection_across_cli_worker_and_source_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    app, directory = sources(tmp_path, monkeypatch)
    result = call(tmp_path, "models", "scan", str(directory))
    assert not app.jobs.recent()
    assert len(result["variants"]) == 3
    keys = [v["key"] for v in result["variants"][:2]]
    args = ("models", operation, str(directory), "--variant", keys[1], "--variant", keys[0])
    plan = call(tmp_path, *args)
    assert not plan["blockers"]
    assert plan["offline"]
    assert all("network" not in step["access"] for step in plan["steps"])
    assert len(plan["steps"]) == (3 if operation == "copy" else 1)

    receipt = call(tmp_path, *args, "--approve", plan["digest"], "--submission-id", "selected")
    job = app.run_worker(receipt["job_id"], 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    (row,) = app.observe(Workspace.MODELS).rows
    details = dict(row.details)
    assert details["variants"] == 2
    assert details["ownership"] == ("managed" if operation == "copy" else "external")
    models = app.materials(app.store.identity()).models
    if operation == "copy":
        directory.rename(tmp_path / "hidden")
    variants = models.catalog.list(Kind.VARIANT)
    assert {models.variant(v.id).files[0].name for v in variants} == {
        result["variants"][0]["files"][0]["name"],
        result["variants"][1]["files"][0]["name"],
    }
    prior = call(tmp_path, *args, "--approve", plan["digest"], "--submission-id", "selected")
    assert prior["job_id"] == job.id


@pytest.mark.parametrize("operation", ["add", "copy"])
def test_register_preserves_complete_split_variant_with_unpadded_metadata_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    app, directory = sources(tmp_path, monkeypatch)
    split = directory / "split"
    split.mkdir()
    first, last = "model-00001-of-00002.gguf", "model-00002-of-00002.gguf"
    (split / first).write_bytes(split_gguf(0, empty_shard=0, padded=False))
    (split / last).write_bytes(
        gguf("qwen4exp", shard=1, count=2, dtype=42, elements=64, payload=18)
    )
    result = call(tmp_path, "models", "scan", str(split))
    assert not result["blockers"]
    (selected,) = result["variants"]
    request = Request(
        f"models.{operation}", str(split), (("variants", canonical([selected["key"]])),)
    )
    review = preview(app, request)
    key = approve(app, review, "split")

    job = app.run_worker(key, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    if operation == "copy":
        split.rename(tmp_path / "hidden")
    models = app.materials(app.store.identity()).models
    (variant,) = models.catalog.list(Kind.VARIANT)
    registered = models.variant(variant.id)
    assert registered.architecture == "qwen4exp"
    assert registered.quantization == ("Q2_0",)
    assert tuple(file.name for file in registered.files) == (first, last)
    (row,) = app.observe(Workspace.MODELS).rows
    assert dict(row.details)["ownership"] == ("managed" if operation == "copy" else "external")


def test_copy_rechecks_selected_source_before_worker_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, directory = sources(tmp_path, monkeypatch)
    result = call(tmp_path, "models", "scan", str(directory))
    choice = result["variants"][0]
    request = Request("models.copy", str(directory), (("variants", canonical([choice["key"]])),))
    review = preview(app, request)
    key = approve(app, review, "copy")
    (directory / choice["files"][0]["name"]).write_bytes(gguf("changed"))

    with pytest.raises(Problem) as error:
        app.run_worker(key, 1)

    assert error.value.reason == Reason.CHANGED
    assert not app.observe(Workspace.MODELS).rows
    assert not app.materials(app.store.identity()).models.catalog.list(Kind.ARTIFACT)


def test_reconcile_verifies_managed_copy_after_lost_publication_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, directory = sources(tmp_path, monkeypatch)
    source = directory / "first.gguf"
    review = preview(app, Request("models.copy", str(source)))
    key = approve(app, review, "interrupted-copy")
    controls = app.operations(job_id=key)

    def lose_acknowledgment(step: Step, intent: str) -> Options:
        controls.perform(step, intent)
        raise OSError

    interrupted = replace(controls, perform=lose_acknowledgment).run(key, 1)
    assert interrupted.state == JobState.UNCERTAIN
    source.rename(tmp_path / "hidden.gguf")
    recovered = app.operations().reconcile(key, interrupted.revision)

    assert recovered.progress[0].state == "succeeded"
    assert dict(recovered.progress[0].outputs)["reused"] is False
    (copy,) = app.materials(app.store.identity()).models.catalog.list(Kind.ARTIFACT)
    assert copy.ownership
    assert not app.observe(Workspace.MODELS).rows
