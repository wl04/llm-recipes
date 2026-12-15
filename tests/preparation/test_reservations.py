from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.preparation import Target
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.domain.contracts import Problem, Reason, Scalar, digest
from llm_recipes.domain.preparation import Output, Work
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.database.jobs import Jobs
from tests.preparation.fixtures import Engine
from tests.preparation.test_execution import admit, start
from tests.preparation.test_planner import BUILD, PREPARE, VERIFY


@pytest.mark.parametrize("profile", ["one", "two"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", "other"),
        ("revision", 2),
        ("settings", "{}"),
        ("device", "gpu:other"),
        ("port", 8900),
        ("access", "docker"),
    ],
)
def test_plan_refuses_test_when_step_differs_from_assessed_target(
    profile: str, field: str, value: Scalar
) -> None:
    class Changed(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            needs = []
            for item in target.needs:
                step = item.producer
                if step and step.kind == "verify" and dict(step.inputs)["profile"] == profile:
                    if field == "access":
                        step = replace(step, access=("docker",))
                    else:
                        fields = dict(step.inputs)
                        fields[field] = value
                        step = replace(step, inputs=tuple(fields.items()))
                needs.append(replace(item, producer=step))
            return replace(target, needs=tuple(needs))

    with pytest.raises(Problem):
        Planner("store", Changed()).plan(VERIFY)


@pytest.mark.parametrize("missing", ["daemon", "release", "closure", "pin"])
def test_build_rejects_unpinned_execution_without_consulting_a_model(missing: str) -> None:
    class Changed(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            image, bundle = target.needs
            assert image.producer is not None
            if missing == "closure":
                image = replace(image, producer=replace(image.producer, requires=()))
            if missing == "pin":
                bundle = replace(bundle, proof=digest("other"))
            return replace(
                target,
                needs=(bundle, image),
                identity=tuple(pair for pair in target.identity if pair[0] != missing),
            )

    with pytest.raises(Problem):
        Planner("store", Changed()).plan(BUILD)


def test_admit_refuses_test_port_when_managed_service_holds_reservation(tmp_path: Path) -> None:
    app = start(tmp_path, Engine())
    ports = Endpoints(app.store)
    ports.reserve(5191, "a" * 64)

    with pytest.raises(Problem) as error:
        admit(app, VERIFY)

    assert error.value.reason == Reason.CONFLICT
    assert not app.jobs.inspect_submission("first")


def test_reserve_refuses_claimed_test_port_until_verified_termination(tmp_path: Path) -> None:
    app = start(tmp_path, Engine())
    ports = Endpoints(app.store)
    receipt = admit(app, VERIFY)

    with pytest.raises(Problem) as error:
        ports.reserve(5190, "a" * 64)

    assert error.value.reason == Reason.CONFLICT
    assert not ports.list()
    assert app.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
    assert ports.reserve(5190, "a" * 64)


@dataclass
class Refusal(Engine):
    journal: Jobs | None = None
    cancellation: bool = False

    def inspect(self, work: Work) -> Output | None:
        assert self.journal is not None
        recent = self.journal.recent()
        if recent and recent[0].progress[0].state == "running" and not self.cancellation:
            return Output(work.step.target, digest("other"), work.identity)
        return super().inspect(work)

    def execute(self, work: Work, intent: str) -> Output:
        assert self.journal is not None
        assert work.step.target == "image"
        assert intent
        job = self.journal.recent()[0]
        self.journal.cancel(job.id, job.revision)
        raise Problem(Reason.FAILED, "Confirmed no effect")


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_releases_claims_on_confirmed_no_effect_even_if_cancelled(
    cancel: bool,
    tmp_path: Path,
) -> None:
    engine = Refusal(vision=False, reuse=False, cancellation=cancel)
    app = start(tmp_path, engine)
    engine.journal = app.jobs
    receipt = admit(app, PREPARE)

    job = app.run_worker(receipt.job_id, 1)
    if cancel and job.state == JobState.UNCERTAIN:
        job = app.operations().reconcile(job.id, job.revision)

    assert job.state == (JobState.CANCELLED if cancel else JobState.FAILED)
    assert not engine.outputs
    assert app.jobs.admit(job.review, "other").job_id != job.id


@pytest.mark.parametrize("scope", ["one", "two"])
def test_plan_rejects_verification_without_assessed_model_dependencies(scope: str) -> None:
    class DetachedModel(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            needs = tuple(
                replace(item, producer=replace(item.producer, requires=("image",)))
                if item.producer and item.key == "check:" + scope
                else item
                for item in target.needs
            )
            return replace(target, needs=needs)

    with pytest.raises(Problem):
        Planner("store", DetachedModel()).plan(VERIFY)


def test_plan_rejects_secondary_test_when_shared_image_is_for_another_release() -> None:
    class OtherRelease(Engine):
        def resolve(self, request: Request) -> Target:
            if request.target == "two":
                return Engine(release="other").resolve(request)
            target = super().resolve(request)
            needs = []
            for need in target.needs:
                step = need.producer
                if step and step.target == "check:two":
                    fields = dict(step.inputs)
                    fields["release"] = "other"
                    step = replace(step, inputs=tuple(fields.items()))
                needs.append(replace(need, producer=step))
            return replace(target, needs=tuple(needs))

    with pytest.raises(Problem):
        Planner("store", OtherRelease()).plan(VERIFY)
