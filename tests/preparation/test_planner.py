import json
from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Request
from llm_recipes.application.preparation import Target
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.domain.contracts import Problem, Reason, Step
from llm_recipes.domain.preparation import Need, State
from tests.preparation.fixtures import Engine

PREPARE = Request("prepare", "one")
BUILD = Request("runtimes.build", "release", offline=True)
VERIFY = Request("prepare", "one", (("verify:one", True), ("verify:two", True)))


def test_plan_budget_includes_only_missing_effects_for_selected_features() -> None:
    engine = Engine()

    review = Planner("store", engine).plan(PREPARE)

    assert [step.kind for step in review.steps] == ["download", "build-image", "convert"]
    assert not review.blockers
    facts = dict(review.facts)
    assert facts["transfer_bytes"] == 15
    assert facts["peak_disk"] == 155
    assert facts["compatibility"] == "preparation_required"
    assert json.loads(str(facts["settings"]))["context"] == 4096
    assert json.loads(str(facts["estimate"]))["peak_disk"] == 155
    resources = {r["role"]: r for r in json.loads(str(facts["resources"]))}
    assert resources["shard"]["state"] == "verified"
    assert resources["projector"]["reason"] == "Missing optional input"
    assert resources["mtp"]["state"] == "disabled"
    assert engine.attempts == []


def test_build_omits_verification_and_model_requirements_without_profile_access() -> None:
    engine = Engine(compatibility="unsupported", source="", gpu="")

    review = Planner("store", engine).plan(BUILD)

    assert not review.blockers
    assert [step.kind for step in review.steps] == ["build-image"]
    assert dict(review.facts)["transfer_bytes"] == 0
    assert "gpu" not in review.steps[0].access


@pytest.mark.parametrize("status", ["unknown", "unsupported"])
def test_plan_blocks_unproven_compatibility_before_admission(status: str) -> None:
    review = Planner("store", Engine(compatibility=status)).plan(PREPARE)

    with pytest.raises(Problem) as error:
        review.require("store", review.digest)

    assert error.value.reason == Reason.BLOCKED
    assert status in review.blockers[0]


@pytest.mark.parametrize(
    "request_options", [(("verify:one", 1),), (("start", True),), (("verify:", True),)]
)
def test_plan_rejects_implicit_or_malformed_test_targets(
    request_options: tuple[tuple[str, int], ...],
) -> None:
    with pytest.raises(Problem):
        Planner("store", Engine()).plan(replace(PREPARE, options=request_options))


@pytest.mark.parametrize("effect", ["start", "verify", "delete", "benchmark"])
def test_plan_rejects_broader_effect_when_adapter_exceeds_intent(effect: str) -> None:
    class Broader(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            extra = Need("service", "persistent", State.REQUIRED, Step(effect, "persistent"))
            return replace(target, needs=(*target.needs, extra))

    with pytest.raises(Problem):
        Planner("store", Broader()).plan(PREPARE)


def test_plan_blocks_offline_miss_but_preserves_explicit_targets() -> None:
    review = Planner("store", Engine()).plan(replace(VERIFY, offline=True))

    assert any("projector" in blocker for blocker in review.blockers)
    assert [s.target for s in review.steps if s.kind == "verify"] == ["check:one", "check:two"]
    assert "gpu:cpu-fixture:1" in review.claims


def test_plan_refuses_missing_test_instead_of_downgrading_to_prepare() -> None:
    class IgnoresTests(Engine):
        def resolve(self, request: Request) -> Target:
            return super().resolve(replace(request, options=()))

    with pytest.raises(Problem):
        Planner("store", IgnoresTests()).plan(VERIFY)


@pytest.mark.parametrize(
    "scope", ["estimate", "device", "model", "release", "revision", "endpoint"]
)
def test_plan_refuses_execution_without_critical_profile_facts(scope: str) -> None:
    class Incomplete(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            if scope == "estimate":
                return replace(target, estimate=None)
            identity = tuple(item for item in target.identity if item[0] != scope)
            return replace(target, identity=identity)

    review = Planner("store", Incomplete()).plan(PREPARE)

    assert any(scope in blocker for blocker in review.blockers)


def test_plan_recomputes_fit_from_bound_context_and_rejects_invalid_settings() -> None:
    engine = Engine()
    planner = Planner("store", engine)
    initial = planner.plan(PREPARE)
    engine.context = 8192

    updated = planner.plan(PREPARE)

    assert initial.digest != updated.digest
    first = json.loads(str(dict(initial.facts)["estimate"]))
    second = json.loads(str(dict(updated.facts)["estimate"]))
    assert first["fit"] == "fits"
    assert second["fit"] == "warning"
    assert updated.warnings
    engine.context = 0
    with pytest.raises(Problem):
        planner.plan(PREPARE)


@pytest.mark.parametrize("staging", [1000, None])
def test_plan_preserves_larger_or_unknown_staging_requirement_from_adapter(
    staging: int | None,
) -> None:
    class Staging(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            assert target.estimate is not None
            return replace(target, estimate=replace(target.estimate, peak_disk=staging))

    review = Planner("store", Staging()).plan(PREPARE)

    assert dict(review.facts)["peak_disk"] == staging
    assert dict(review.facts)["additional_disk"] == staging
    assert json.loads(str(dict(review.facts)["estimate"]))["peak_disk"] == staging
    if staging is None:
        assert json.loads(str(dict(review.facts)["estimate"]))["fit"] == "unknown"
        assert any("staging" in reason for reason in review.blockers)


def test_plan_blocks_fit_when_conversion_scratch_is_unknown() -> None:
    class UnknownScratch(Engine):
        def resolve(self, request: Request) -> Target:
            target = super().resolve(request)
            needs = tuple(
                replace(item, scratch=None) if item.key == "packed" else item
                for item in target.needs
            )
            return replace(target, needs=needs)

    review = Planner("store", UnknownScratch()).plan(PREPARE)

    assert json.loads(str(dict(review.facts)["estimate"]))["fit"] == "unknown"
    assert dict(review.facts)["additional_disk"] is None
    assert review.blockers
