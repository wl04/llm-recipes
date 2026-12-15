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
