from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Progress, Receipt, Request
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview


def selection(mode: str, *keys: str) -> Request:
    return Request("cleanup", mode, (("selection", canonical(sorted(keys))),))


def test_forget_removes_only_reviewed_metadata_and_never_external_bytes(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    catalog = app.profiles().catalog
    (model,) = catalog.list(Kind.MODEL)
    (artifact,) = catalog.list(Kind.ARTIFACT)
    file = tmp_path / "model.gguf"
    assert file.exists()
    protected = preview(app, selection("forget", model.id))
    assert profile.id in str(protected.blockers)
    app.profiles().remove(profile.id, 1)
    assert preview(app, selection("storage", artifact.id)).blockers

    for number, key in enumerate((model.id, profile.draft.model, artifact.id)):
        review = preview(app, selection("forget", key))
        assert dict(review.facts)["reclaimable_bytes"] == 0
        job = approve(app, review, f"forget-{number}")
        result = app.run_worker(job, 1)
        assert result.state == JobState.SUCCEEDED
        assert dict(result.progress[0].outputs)["removed"] == key
        assert file.exists()

    assert not catalog.list(Kind.ARTIFACT)
    assert catalog.get(profile.draft.release).kind == Kind.RELEASE


def test_cleanup_refuses_revised_references_without_admitting_work(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    catalog = app.profiles().catalog
    app.profiles().remove(profile.id, 1)
    (model,) = catalog.list(Kind.MODEL)
    review = preview(app, selection("forget", model.id))
    assert not review.blockers
    app.profiles().create(profile.draft)

    changed = app.operations(spawn=lambda *_: None).approve(review, "stale")

    assert isinstance(changed, Review)
    assert changed.blockers
    assert not app.jobs.inspect_submission("stale")
    assert catalog.get(model.id) == model


def test_clear_retains_receipts_and_live_catalog_after_cli_loses_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile = selected(tmp_path, External())
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    jobs = app.jobs.recent()
    assert len(jobs) == 2
    keys = [job.id for job in jobs]
    retained = app.jobs.inspect_submission("install")
    assert retained
    review = call(tmp_path, "cleanup", "history", *keys)
    assert review["digest"] == preview(app, selection("history", *keys)).digest
    assert call(tmp_path, "cleanup", "list", "history")["rows"]

    key = approve(app, preview(app, selection("history", *keys)), "clear")
    completed = app.run_worker(key, 1)

    assert completed.state == JobState.SUCCEEDED
    assert app.jobs.recent() == (completed,)
    assert app.profiles().get(profile.id) == profile
    receipt = app.operations().approve(jobs[0].review, "install")
    assert isinstance(receipt, Receipt)
    assert receipt == app.jobs.inspect_submission("install")
    assert receipt.history_cleared
    assert receipt.job_id == retained.job_id
    with pytest.raises(Problem) as conflict:
        app.operations().approve(jobs[1].review, "install")
    assert conflict.value.reason == Reason.CONFLICT


def test_reconcile_commits_only_the_started_item_without_advancing_the_batch(
    tmp_path: Path,
) -> None:
    app, _ = selected(tmp_path, External())
    catalog = app.profiles().catalog
    catalog.publish(tuple(Resource(key, Kind.RUNTIME, key, "{}") for key in ("a", "b", "c")))
    review = preview(app, selection("forget", "b", "a"))
    key = approve(app, review, "two")
    assert app.jobs.claim(key, 1, "worker", review.digest)
    assert app.jobs.begin(key, "worker", 0)
    interrupted = app.jobs.inspect_job(key)

    reconciled = app.operations().reconcile(key, interrupted.revision)

    assert reconciled.state == JobState.BLOCKED
    assert reconciled.progress[0].state == "succeeded"
    assert reconciled.progress[1].state == "unstarted"
    assert {item.id for item in catalog.list(Kind.RUNTIME)} & {"a", "b", "c"} == {"b", "c"}
    assert app.jobs.cancel(key, reconciled.revision).state == JobState.CANCELLED


def test_finish_keeps_metadata_and_claim_on_mismatched_removal_receipt(tmp_path: Path) -> None:
    app, _ = selected(tmp_path, External())
    catalog = app.profiles().catalog
    catalog.publish((Resource("a", Kind.RUNTIME, "A", "{}"),))
    review = preview(app, selection("forget", "a"))
    key = approve(app, review, "a")
    assert app.jobs.claim(key, 1, "worker", review.digest)
    intent = app.jobs.begin(key, "worker", 0)
    assert intent

    result = app.jobs.finish(
        key, "worker", intent, Progress("succeeded", outputs=(("removed", "b"),))
    )

    assert result.state == JobState.UNCERTAIN
    assert catalog.get("a").label == "A"
    with pytest.raises(Problem):
        catalog.publish((Resource("b", Kind.RUNTIME, "B", "{}"),))
