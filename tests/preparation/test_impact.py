from dataclasses import replace

import pytest

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.application.runtimes.updates import Profile, Status, compare
from tests.preparation.fixtures import Engine
from tests.preparation.test_planner import PREPARE
from tests.runtimes.test_updates import CURRENT, NEXT, RELEASES


@pytest.mark.parametrize(
    ("field", "value", "restart", "repack"),
    [
        ("revision", 2, False, False),
        ("endpoint", "localhost:8888", True, False),
        ("context", 8192, True, False),
        ("projector", "new pin", True, True),
        ("source", "different", True, True),
        ("release", "new release", True, True),
        ("vision", False, True, True),
    ],
)
def test_impact_invalidates_only_dependent_artifacts_after_profile_change(
    field: str, value: object, restart: bool, repack: bool
) -> None:
    from llm_recipes.application.preparation.impact import impact

    engine = Engine()
    current = engine.resolve(PREPARE)
    setattr(engine, field, value)
    proposed = engine.resolve(PREPARE)

    result = impact(current, proposed)

    assert result.restart == restart
    assert result.verification == restart
    assert result.conversions == (("packed",) if repack else ())
    assert ("main" in result.reused) == (field != "source")
    assert "image" not in result.reused
    assert dict(current.settings)["context"] == 4096
    assert not engine.attempts


def test_compare_reports_per_profile_release_impact_without_switching_profiles() -> None:
    from llm_recipes.application.preparation.impact import project_update

    engines = {
        "one": Engine(vision=False, release=CURRENT.bundle),
        "two": Engine(representation="exl3", release=CURRENT.bundle),
    }
    profiles = tuple(Profile(key, CURRENT) for key in engines)

    def resolve(profile: str, runtime: Runtime) -> Engine:
        return replace(engines[profile], release=runtime.bundle)

    (proposal,) = compare(
        (CURRENT,),
        RELEASES,
        profiles,
        project=lambda profile, runtime: project_update(
            profile, runtime, lambda key, pin: resolve(key, pin).resolve(PREPARE)
        ),
    )

    assert proposal.status is Status.AVAILABLE
    assert proposal.proposal is not None
    assert proposal.proposal.runtime == NEXT
    first, second = proposal.profiles
    assert first.impact is not None
    assert first.impact.conversions == ("packed",)
    assert second.impact is not None
    assert not second.impact.conversions
    assert all(engine.release == CURRENT.bundle for engine in engines.values())


@pytest.mark.parametrize("issue", ["unresolved", "unavailable"])
def test_compare_keeps_other_profile_impacts_when_one_input_is_unresolved(issue: str) -> None:
    from llm_recipes.application.preparation import Target
    from llm_recipes.application.preparation.impact import project_update
    from llm_recipes.domain.contracts import Problem, Reason
    from llm_recipes.domain.preparation import Need, State

    def resolve(profile: str, runtime: Runtime) -> Target:
        target = Engine(release=runtime.bundle).resolve(PREPARE)
        if profile == "one":
            if issue == "unavailable":
                raise Problem(Reason.UNAVAILABLE, "Cannot open model")
            return replace(target, needs=(Need("model", "weights", State.UNKNOWN),))
        return target

    (proposal,) = compare(
        (CURRENT,),
        RELEASES,
        (Profile("one", CURRENT), Profile("two", CURRENT)),
        project=lambda profile, runtime: project_update(profile, runtime, resolve),
    )

    first, second = proposal.profiles
    assert first.impact is None
    assert second.impact is not None
    assert second.impact.restart
