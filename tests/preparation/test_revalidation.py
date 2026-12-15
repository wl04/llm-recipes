from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.preparation import Target
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.preparation import Output, State, Work
from tests.preparation.fixtures import Engine
from tests.preparation.test_execution import admit, start
from tests.preparation.test_planner import PREPARE, VERIFY


@pytest.mark.parametrize("retry", [False, True])
def test_resolve_preserves_offline_policy_for_local_job(tmp_path: Path, retry: bool) -> None:
    observations: list[Request] = []

    class Observed(Engine):
        def resolve(self, request: Request) -> Target:
            observations.append(request)
            return super().resolve(request)

    app = start(tmp_path, Observed(vision=False, fail="image" if retry else ""))
    receipt = admit(app, VERIFY)
    offline = replace(app, offline=True)
    controls = offline.operations(spawn=lambda *_: None)
    failed = app.run_worker(receipt.job_id, 1) if retry else None
    observations.clear()

    if failed:
        assert controls.retry_failed(receipt.job_id, failed.revision).offline
    else:
        controls.resume(receipt.job_id, 1)
        assert offline.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED

    assert {request.target for request in observations} == {"one", "two"}
    assert all(request.offline for request in observations)


def test_retry_keeps_stricter_approval_after_restart_in_online_launcher(tmp_path: Path) -> None:
    observed: list[bool] = []

    class Observed(Engine):
        def resolve(self, request: Request) -> Target:
            observed.append(request.offline)
            return super().resolve(request)

    engine = Observed(vision=False, fail="image")
    app = start(tmp_path, engine)
    first = admit(app)
    job = app.run_worker(first.job_id, 1)
    engine.fail = ""
    offline = replace(app, offline=True).operations(spawn=lambda *_: None)
    retry = offline.retry_failed(job.id, job.revision)
    receipt = app.jobs.admit(retry, "offline-retry")
    observed.clear()

    result = app.run_worker(receipt.job_id, 1)

    assert result.state == JobState.SUCCEEDED
    assert observed
    assert all(observed)


def test_prepare_retains_approved_partial_cost_after_verified_publication(tmp_path: Path) -> None:
    class Partial(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            needs = tuple(
                replace(item, state=State.INCOMPLETE, partial=7, reason="Resume")
                if item.key == "projector" and item.key not in self.outputs
                else item
                for item in target.needs
            )
            return replace(target, needs=needs)

    engine = Partial()
    app = start(tmp_path, engine)
    receipt = admit(app, PREPARE)

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    assert dict(job.review.facts)["additional_disk"] == 148
    assert [work.step.target for work in engine.attempts] == ["projector", "image", "packed"]


@pytest.mark.parametrize("cancel", [True, False])
def test_reconcile_releases_claims_on_confirmed_absence(tmp_path: Path, cancel: bool) -> None:
    class Interrupted(Engine):
        def execute(self, work: Work, intent: str) -> Output:
            self.attempts.append(work)
            assert intent
            if cancel:
                active = app.jobs.recent()[0]
                app.operations().cancel(active.id, active.revision)
            raise Problem(Reason.UNCERTAIN, "Interrupted")

        def recover(self, work: Work, intent: str) -> Output:
            assert self.attempts == [work]
            assert intent not in self.intents
            raise Problem(Reason.FAILED, "Writer exited before creating an output")

    app = start(tmp_path, Interrupted())
    receipt = admit(app)
    job = app.run_worker(receipt.job_id, 1)
    assert job.state == JobState.UNCERTAIN
    assert job.cancel_requested == cancel

    result = app.operations().reconcile(job.id, job.revision)

    assert result.state == (JobState.CANCELLED if cancel else JobState.FAILED)
    assert admit(app, key="other").job_id != job.id
