from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.capacity import Demand, Device, estimate
from llm_recipes.domain.compatibility import Check, assess
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.recommendations import (
    Candidate,
    Override,
    Preset,
    Target,
    configure,
    rank,
)

TARGET = Target("model:a", "engine:1", ("gpu:a",))
FIELDS = (
    Setting("context", "Context", "int", 8, "Window", ("capacity",), "tokens", 1, 64),
    Setting("slots", "Slots", "int", 1, "Concurrency", ("capacity",), minimum=1),
    Setting("vision", "Vision", "bool", False, "Use projector", ("prepare",)),
)
PRESET = Preset("parallel", TARGET, (("context", 16), ("slots", 2)), "adapter manifest")
DEMAND = Demand(
    8,
    1,
    8,
    "dense",
    (Device("gpu:a", 32, 1, 1, (16,), 1), Device("host", 32, 1, 1, (), 0)),
    ((16,),),
    "inventory",
)
SUPPORTED = assess((Check("architecture", True, "Engine supports this model", ""),))
BASE = Candidate(TARGET, SUPPORTED, estimate(DEMAND), "Small resident footprint")


def test_rank_prefers_direct_support_then_lower_staging_cost_in_any_input_order() -> None:
    conversion = assess((Check("layout", True, "Packing needed", "Convert", preparation=True),))
    packed = replace(BASE, target=replace(TARGET, model="packed"), compatibility=conversion)
    large = replace(
        BASE,
        target=replace(TARGET, model="large"),
        estimate=estimate(replace(DEMAND, stages=((32,),))),
    )

    forward = rank((packed, large, BASE))
    reverse = rank((BASE, large, packed))

    assert forward.eligible == (BASE, large, packed)
    assert reverse == forward
    assert not forward.excluded


def test_rank_explains_absent_recommendations_for_unproven_or_ineligible_candidates() -> None:
    unsupported = assess((Check("vision", False, "No projector", "Disable vision"),))
    candidates = (
        replace(BASE, compatibility=unsupported),
        replace(BASE, compatibility=assess(())),
        replace(BASE, estimate=estimate(replace(DEMAND, slots=3))),
        replace(BASE, estimate=estimate(replace(DEMAND, layout=None))),
        replace(BASE, preset=PRESET),
    )

    result = rank(candidates)

    assert not result.eligible
    assert len(result.excluded) == 5
    assert all(item.reasons for item in result.excluded)
    assert rank((candidates[-1],), supported=(PRESET,)).eligible == (candidates[-1],)


def test_configure_keeps_release_defaults_until_an_explicit_choice() -> None:
    config = configure(FIELDS, (), TARGET, supported=(PRESET,))

    assert config.effective == (("context", 8), ("slots", 1), ("vision", False))
    assert set(dict(config.sources).values()) == {"engine:1"}
    assert not config.differences


def test_configure_preserves_overrides_and_reports_diff_when_recommendations_refresh() -> None:
    overrides = (("context", 24),)
    changed = replace(PRESET, values=(("slots", 3), ("context", 32)))

    initial = configure(FIELDS, overrides, TARGET, supported=(PRESET,), selected=PRESET)
    refreshed = configure(FIELDS, overrides, TARGET, supported=(changed,), selected=changed)

    assert initial.effective == (("context", 24), ("slots", 2), ("vision", False))
    assert refreshed.effective == (("context", 24), ("slots", 3), ("vision", False))
    assert initial.differences == (Override("context", 16, 24),)
    assert refreshed.differences == (Override("context", 32, 24),)
    assert dict(refreshed.sources) == {
        "context": "user",
        "slots": "adapter manifest",
        "vision": "engine:1",
    }


@pytest.mark.parametrize(
    "other",
    [
        replace(PRESET, target=replace(TARGET, model="model:b")),
        replace(PRESET, target=replace(TARGET, runtime="engine:2")),
        replace(PRESET, target=replace(TARGET, devices=("gpu:b",))),
        replace(PRESET, values=(("context", 8),)),
    ],
)
def test_configure_rejects_unsupported_or_transferred_preset_despite_matching_name(
    other: Preset,
) -> None:
    supported = (PRESET,) if other.target == TARGET else (other,)

    with pytest.raises(Problem) as error:
        configure(FIELDS, (), TARGET, supported=supported, selected=other)

    assert error.value.reason is Reason.UNSUPPORTED
    assert not rank((replace(BASE, preset=other),), supported=supported).eligible


def test_configure_refuses_invalid_preset_even_if_overrides_hide_the_value() -> None:
    invalid = replace(PRESET, values=(("context", 100),))

    with pytest.raises(Problem) as error:
        configure(FIELDS, (("context", 8),), TARGET, supported=(invalid,), selected=invalid)

    assert error.value.reason is Reason.INVALID
