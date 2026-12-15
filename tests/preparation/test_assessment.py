from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.capacity import Allocation, Demand, Device
from llm_recipes.domain.compatibility import Check
from llm_recipes.domain.contracts import Options, Problem
from llm_recipes.domain.recommendations import Preset
from tests.preparation.fixtures import Engine
from tests.preparation.test_planner import PREPARE

CONTEXT = Setting("context", "Context", "int", 8, "Window", ("capacity",), "tokens", 1, 1024)
GPU = Device("gpu:one", 200, 10, 6, (32, 48), 4)
HOST = Device("host", 100, 5, 10, (), 0)
CHECK = Check("layout", True, "Complete", "")


def demand(options: Options) -> Demand:
    context = dict(options)["context"]
    assert type(context) is int
    return Demand(
        context,
        1,
        16,
        "dense",
        (GPU, HOST),
        (),
        "fixture",
        settings=options,
        extras=(Allocation("host", "temporary", 1, "metadata", upper_bytes=3),),
    )


def test_assess_applies_only_chosen_preset_and_recomputes_capacity_from_overrides() -> None:
    from llm_recipes.application.preparation.assessment import Selection

    selection = Selection("model", "bundle-1", (GPU.name,), (CONTEXT,))
    preset = Preset("small", selection.target, (("context", 4),), "engine")

    result = selection.assess(
        (("context", 20),), demand, lambda _: (CHECK,), supported=(preset,), selected=preset
    )

    assert result.configuration.effective == (("context", 20),)
    assert result.configuration.differences[0].suggested == 4
    assert result.estimate.fit == "warning"
    assert not result.estimate.blockers
    assert result.estimate.allocations[-1].upper_bytes == 3
    assert not result.rank().eligible
    default = selection.assess((), demand, lambda _: (CHECK,), supported=(preset,))
    assert default.configuration.effective == (("context", 8),)
    assert default.rank().eligible[0].target == selection.target


def test_assess_rejects_unknown_setting_before_evaluating_placement() -> None:
    from llm_recipes.application.preparation.assessment import Selection

    selection = Selection("model", "bundle-1", (GPU.name,), (CONTEXT,))

    with pytest.raises(Problem):
        selection.assess(
            (("unsupported", 1),), lambda _: pytest.fail("unexpected placement"), lambda _: (CHECK,)
        )


def test_apply_blocks_execution_when_device_or_compatibility_evidence_is_missing() -> None:
    from llm_recipes.application.preparation.assessment import Selection

    selection = Selection("model", "bundle-1", (GPU.name,), (CONTEXT,))
    check = Check("driver", None, "No evidence", "Inspect driver")
    result = selection.assess(
        (), lambda opts: replace(demand(opts), layout=None), lambda _: (check,)
    )
    target = Engine(gpu=GPU.name, source="model").resolve(PREPARE)
    target = replace(
        target,
        settings=result.configuration.effective,
    )

    assessed = result.apply(target)

    assert assessed.compatibility == "unknown"
    assert any("driver" in problem for problem in assessed.blockers)
    assert any("cache" in problem for problem in assessed.blockers)
    assert assessed.estimate is not None
    assert assessed.estimate.fit == "unknown"
    assert assessed.estimate.allocations[-1].upper_bytes == 3


def test_assess_refuses_placement_for_other_hardware() -> None:
    from llm_recipes.application.preparation.assessment import Selection

    selection = Selection("model", "bundle-1", ("gpu:other",), (CONTEXT,))

    with pytest.raises(Problem):
        selection.assess((), demand, lambda _: (CHECK,))


@pytest.mark.parametrize("wrong", ["context", "slots", "settings"])
def test_assess_refuses_demand_that_does_not_model_effective_workload(wrong: str) -> None:
    from llm_recipes.application.preparation.assessment import Selection

    slots = Setting("slots", "Slots", "int", 2, "Parallel requests", ("capacity",))
    selection = Selection("model", "bundle-1", (GPU.name,), (CONTEXT, slots))

    def stale(options: Options) -> Demand:
        return replace(
            demand(options),
            context=8 if wrong == "context" else 20,
            slots=1 if wrong == "slots" else 2,
            settings=() if wrong == "settings" else options,
        )

    with pytest.raises(Problem):
        selection.assess((("context", 20),), stale, lambda _: (CHECK,))
