from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, digest
from llm_recipes.domain.preparation import Output, Work
from tests.preparation.fixtures import Engine
from tests.preparation.test_planner import BUILD, PREPARE, VERIFY


def start(tmp_path: Path, engine: Engine) -> Launcher:
    app = launcher(None, False, authority=tmp_path / "registry", preparation=engine)
    app.store.initialize()
    return app


def admit(app: Launcher, intent: Request = PREPARE, key: str = "first") -> Receipt:
    ops = app.operations(spawn=lambda *_: None)
    scope = Workspace.RUNTIMES if intent.operation == "runtimes.build" else Workspace.PROFILES
    result = ops.approve(ops.preview(intent, app.observe(scope)), key)
    assert isinstance(result, Receipt)
    return result


@pytest.mark.parametrize(
    ("engine", "targets"),
    [
        (Engine(), ["projector", "image", "packed"]),
        (Engine(vision=False, mtp=True), ["mtp", "image", "packed"]),
        (Engine(vision=False, representation="exl3"), ["image"]),
    ],
)
def test_prepare_executes_missing_slots_once_and_reports_verified_noop_after_restart(
    tmp_path: Path, engine: Engine, targets: list[str]
) -> None:
    app = start(tmp_path, engine)
    receipt = admit(app)
    restarted = launcher(None, False, authority=app.store.authority, preparation=engine)

    job = restarted.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    assert [work.step.target for work in engine.attempts] == targets
    assert all(
        progress.outputs == engine.outputs[key].receipt()
        for key, progress in zip(targets, job.progress, strict=True)
    )
    assert restarted.run_worker(job.id, 1) == job
    assert len(engine.attempts) == len(targets)
    ready = restarted.operations().preview(PREPARE, restarted.observe(Workspace.PROFILES))
    assert not ready.blockers
    assert not ready.steps
    assert dict(ready.facts)["peak_disk"] == 0
    with pytest.raises(Problem):
        app.operations().approve(ready, "noop")


def test_prepare_checks_each_selected_profile_on_one_image_without_persistent_start(
    tmp_path: Path,
) -> None:
    engine = Engine()
    app = start(tmp_path, engine)
    receipt = admit(app, VERIFY)

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    assert [w.step.kind for w in engine.attempts] == [
        "download",
        "build-image",
        "convert",
        "verify",
        "verify",
    ]
    assert [w.step.target for w in engine.attempts[-2:]] == ["check:one", "check:two"]
    assert all(engine.outputs["image"] in w.inputs for w in engine.attempts[-3:])
    assert job.progress[-1].outputs != job.progress[-2].outputs


@pytest.mark.parametrize(
    "field", ["revision", "context", "source", "projector", "release", "gpu", "endpoint"]
)
def test_approve_returns_changed_review_when_pinned_material_drifts(
    tmp_path: Path, field: str
) -> None:
    engine = Engine()
    app = start(tmp_path, engine)
    ops = app.operations(spawn=lambda *_: pytest.fail("unexpected spawn"))
    review = ops.preview(PREPARE, app.observe(Workspace.PROFILES))
    setattr(engine, field, 2 if field in ("revision", "context") else "different")

    result = ops.approve(review, "stale")

    assert isinstance(result, Review)
    assert result.digest != review.digest
    assert not app.jobs.recent()


def test_prepare_blocks_downstream_work_when_profile_revision_changes_mid_job(
    tmp_path: Path,
) -> None:
    engine = Engine(drift_after="projector")
    app = start(tmp_path, engine)
    receipt = admit(app)

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.BLOCKED
    assert [w.step.target for w in engine.attempts] == ["projector"]
    assert engine.revision == 2


def test_prepare_blocks_second_target_when_first_check_observes_image_replacement(
    tmp_path: Path,
) -> None:
    engine = Engine(replace_after="check:one")
    app = start(tmp_path, engine)
    receipt = admit(app, VERIFY)

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.BLOCKED
    assert "check:two" not in engine.outputs


@pytest.mark.parametrize("reuse", [False, True])
def test_prepare_accepts_another_writers_output_only_with_explicit_reuse(
    tmp_path: Path, reuse: bool
) -> None:
    engine = Engine(reuse=reuse)
    app = start(tmp_path, engine)
    ops = app.operations(spawn=lambda *_: None)
    review = ops.preview(PREPARE, app.observe(Workspace.PROFILES))
    other = admit(app, BUILD, "writer")
    assert app.run_worker(other.job_id, 1).state == JobState.SUCCEEDED

    result = ops.approve(review, "followup")

    if not reuse:
        assert isinstance(result, Review)
        assert result.digest != review.digest
        assert not ops.inspect_submission("followup")
    else:
        assert isinstance(result, Receipt)
        assert app.run_worker(result.job_id, 1).state == JobState.SUCCEEDED
        assert [w.step.target for w in engine.attempts] == ["image", "projector", "packed"]


def test_reconcile_binds_original_producer_after_interrupted_conversion_and_profile_edit(
    tmp_path: Path,
) -> None:
    engine = Engine(interrupt="packed")
    app = start(tmp_path, engine)
    receipt = admit(app)
    job = app.run_worker(receipt.job_id, 1)
    assert job.state == JobState.UNCERTAIN
    engine.revision += 1
    engine.source = "edited"
    recovered = launcher(None, False, authority=app.store.authority, preparation=engine)

    result = recovered.operations().reconcile(job.id, job.revision)

    assert result.state == JobState.SUCCEEDED
    assert result.progress[-1].outputs == engine.outputs["packed"].receipt()
    assert engine.revision == 2
    assert len(engine.attempts) == 3


def test_reconcile_preserves_claim_when_interrupted_producer_output_is_replaced(
    tmp_path: Path,
) -> None:
    engine = Engine(interrupt="image")
    app = start(tmp_path, engine)
    receipt = admit(app)
    job = app.run_worker(receipt.job_id, 1)
    engine.outputs["image"] = replace(engine.outputs["image"], proof=digest("other"))

    result = app.operations().reconcile(job.id, job.revision)

    assert result.state == JobState.UNCERTAIN
    with pytest.raises(Problem):
        app.jobs.admit(job.review, "competing")


def test_retry_runs_only_failed_conversion_and_reuses_verified_inputs(tmp_path: Path) -> None:
    engine = Engine(fail="packed")
    app = start(tmp_path, engine)
    receipt = admit(app, VERIFY)
    job = app.run_worker(receipt.job_id, 1)
    assert job.state == JobState.FAILED
    engine.fail = ""
    ops = app.operations(spawn=lambda *_: None)

    retry = ops.retry_failed(job.id, job.revision)

    assert [step.target for step in retry.steps] == ["packed"]
    assert dict(retry.facts)["peak_disk"] == 40
    assert dict(retry.facts)["transfer_bytes"] == 0
    later = ops.approve(retry, "retry")
    assert isinstance(later, Receipt)
    assert app.run_worker(later.job_id, 1).state == JobState.SUCCEEDED
    assert [w.step.target for w in engine.attempts] == ["projector", "image", "packed", "packed"]


def test_plan_rejects_cached_result_from_unrelated_producer() -> None:
    engine = Engine()
    engine.outputs["image"] = Output("image", digest("bytes"), digest("other"))

    with pytest.raises(Problem) as error:
        Planner("store", engine).plan(PREPARE)

    assert error.value.reason == Reason.CHANGED


def test_prepare_retains_claim_if_worker_cannot_verify_returned_output(tmp_path: Path) -> None:
    class WrongOutput(Engine):
        def execute(self, work: Work, intent: str) -> Output:
            result = super().execute(work=work, intent=intent)
            return replace(result, proof=digest("not observed"))

    engine = WrongOutput()
    app = start(tmp_path, engine)
    receipt = admit(app)

    result = app.run_worker(receipt.job_id, 1)

    assert result.state == JobState.UNCERTAIN
    assert len(engine.attempts) == 1


def test_retry_preserves_parent_until_dependent_attempt_finishes(tmp_path: Path) -> None:
    engine = Engine(fail="image")
    app = start(tmp_path, engine)
    receipt = admit(app)
    first = app.run_worker(receipt.job_id, 1)
    ops = app.operations(spawn=lambda *_: None)
    second = ops.approve(ops.retry_failed(first.id, first.revision), "second")
    assert isinstance(second, Receipt)

    with pytest.raises(Problem) as error:
        app.jobs.clear(first.id, first.revision)

    assert error.value.reason == Reason.BLOCKED
    failed = app.run_worker(second.job_id, 1)
    assert failed.state == JobState.FAILED
    assert failed.attempt == 2
    app.jobs.clear(first.id, first.revision)
    engine.fail = ""
    third = ops.approve(ops.retry_failed(failed.id, failed.revision), "third")
    assert isinstance(third, Receipt)
    final = app.run_worker(third.job_id, 1)
    assert final.state == JobState.SUCCEEDED
    assert final.attempt == 3


def test_submit_refuses_retry_when_parent_cleared_between_review_and_transaction(
    tmp_path: Path,
) -> None:
    app = start(tmp_path, Engine(fail="image"))
    first = app.run_worker(admit(app).job_id, 1)
    review = app.operations().retry_failed(first.id, first.revision)
    app.jobs.clear(first.id, first.revision)

    with pytest.raises(Problem):
        app.jobs.submit(review, "orphaned")

    assert not app.jobs.inspect_submission("orphaned")
