from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.preparation import Target
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.domain.contracts import Problem, Reason, Scalar, Step, digest
from llm_recipes.domain.preparation import Need, Output, State, Work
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


@pytest.mark.parametrize("issue", ["unrelated", "unpinned", "daemon", "orphan", "duplicate"])
def test_build_refuses_extraneous_or_unbound_effects(issue: str) -> None:
    class Extra(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            runtime, bundle = target.needs
            assert runtime.producer
            ref = "registry.example.org/base@sha256:" + "a" * 64
            if issue == "unpinned":
                ref = "registry.example.org/base:latest"
            daemon = "other" if issue == "daemon" else "cpu-fixture"
            pull = Step(
                "pull-base", ref, (("daemon", daemon),), size=8, access=("network", "docker")
            )
            base = Need("base", ref, State.MISSING, pull)
            build = replace(runtime.producer, requires=("bundle", ref))
            needs: tuple[Need, ...] = (base, bundle, replace(runtime, producer=build))
            if issue == "unrelated":
                needs = (base, bundle, runtime)
            elif issue == "orphan":
                needs = (base, bundle)
            elif issue == "duplicate":
                needs += (Need("runtime", "extra", State.MISSING, replace(build, target="extra")),)
            return replace(target, needs=needs)

    with pytest.raises(Problem):
        Planner("store", Extra()).plan(replace(BUILD, offline=False))


@pytest.mark.parametrize("issue", ["unknown", "unsupported", "capacity", "blocker"])
def test_plan_keeps_secondary_blockers_in_non_admissible_verification_review(issue: str) -> None:
    class Secondary(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            if request.target != "two":
                return target
            if issue == "capacity":
                return replace(target, estimate=None)
            if issue == "blocker":
                return replace(target, blockers=("Missing explicit selection",))
            return replace(target, compatibility=issue)

    review = Planner("store", Secondary()).plan(VERIFY)

    assert "verify:two:identity" in dict(review.facts)
    expected = "Missing explicit selection" if issue == "blocker" else issue
    assert any("two" in text and expected in text for text in review.blockers)
    with pytest.raises(Problem) as blocked:
        review.require("store", review.digest)
    assert blocked.value.reason == Reason.BLOCKED


@pytest.mark.parametrize("scope", ["hardware", "estimate", "claims"])
def test_approve_requires_new_decision_when_secondary_evidence_changes(
    tmp_path: Path, scope: str
) -> None:
    from llm_recipes.application.contracts import Workspace
    from llm_recipes.domain.contracts import Review

    class Secondary(Engine):
        changed = False

        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            if not self.changed or request.target != "two":
                return target
            if scope == "hardware":
                return replace(target, identity=(*target.identity, ("hardware", digest("other"))))
            if scope == "claims":
                return replace(target, claims=("secondary:lock",))
            assert target.estimate
            return replace(target, estimate=replace(target.estimate, fit="warning"))

    engine = Secondary()
    app = start(tmp_path, engine)
    ops = app.operations(spawn=lambda *_: pytest.fail("unexpected dispatch"))
    before = ops.preview(VERIFY, app.observe(Workspace.PROFILES))
    engine.changed = True

    after = ops.approve(before, "test")

    assert isinstance(after, Review)
    assert before.digest != after.digest
    if scope == "claims":
        assert "secondary:lock" in after.claims
    assert not app.jobs.recent()


def test_build_deduplicates_identical_bundle_requirements_before_validating_closure() -> None:
    class Shared(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            image, bundle = target.needs
            return replace(target, needs=(image, bundle, bundle))

    review = Planner("store", Shared()).plan(BUILD)

    assert [step.target for step in review.steps] == ["image"]
    assert not review.blockers


def test_worker_releases_claims_when_cancellation_races_verified_reuse(tmp_path: Path) -> None:
    class Reusing(Engine):
        def inspect(self, work: Work) -> Output | None:
            recent = app.jobs.recent()
            if recent and recent[0].progress[0].state == "running":
                app.jobs.cancel(recent[0].id, recent[0].revision)
                return Output(work.step.target, digest("other"), work.identity)
            return None

    engine = Reusing(vision=False, reuse=True)
    app = start(tmp_path, engine)
    receipt = admit(app)
    job = app.run_worker(receipt.job_id, 1)
    assert not engine.attempts
    restarted = replace(app, preparation=Engine()).operations()

    result = restarted.reconcile(job.id, job.revision)

    assert result.state == JobState.CANCELLED
    assert not engine.intents
    assert admit(app, key="other").job_id != job.id


def test_build_pulls_exact_required_base_before_building_on_selected_daemon(tmp_path: Path) -> None:
    ref = "registry.example.org/base@sha256:" + "c" * 64

    class WithBase(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            image, bundle = target.needs
            assert image.producer is not None
            build = replace(image.producer, requires=(bundle.key, ref))
            pull = Step(
                "pull-base", ref, (("daemon", "cpu-fixture"),), size=8, access=("docker", "network")
            )
            base = Need("base", ref, State.MISSING, pull)
            return replace(target, needs=(replace(image, producer=build), bundle, base))

    engine = WithBase()
    app = start(tmp_path, engine)
    assert Planner("store", engine).plan(BUILD).blockers
    receipt = admit(app, replace(BUILD, offline=False))

    job = app.run_worker(receipt.job_id, 1)

    assert job.state == JobState.SUCCEEDED
    assert [work.step.target for work in engine.attempts] == [ref, "image"]
    assert engine.attempts[-1].inputs[-1] == engine.outputs[ref]
