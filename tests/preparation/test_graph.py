from dataclasses import replace
from itertools import permutations

import pytest

from llm_recipes.domain.contracts import Problem, Reason, Step
from llm_recipes.domain.preparation import Need, Output, State, Work, costs, ordered

BUNDLE = Need("bundle", "manifest", State.VERIFIED, proof="a" * 64)
IMAGE = Need(
    "runtime",
    "image",
    State.MISSING,
    Step("build-image", "image", requires=("manifest",), size=80),
    scratch=90,
)
ASSET = Need(
    "projector",
    "file",
    State.INCOMPLETE,
    Step("download", "file", size=50, access=("network",)),
    partial=20,
)
CONVERSION = Need(
    "conversion",
    "packed",
    State.REQUIRED,
    Step("convert", "packed", requires=("image", "file"), size=25),
    scratch=5,
)


def test_ordered_deduplicates_producers_in_stable_order_across_input_permutations() -> None:
    for items in permutations((IMAGE, BUNDLE, ASSET, CONVERSION)):
        result = ordered((*items, IMAGE))

        assert [need.key for need in result] == ["file", "manifest", "image", "packed"]


def test_costs_includes_existing_partial_and_peak_scratch_without_summing_scratch() -> None:
    needs = ordered((BUNDLE, IMAGE, ASSET, CONVERSION))

    budget = costs(needs)

    assert budget.transfer == 50
    assert budget.peak == 220
    assert budget.additional == 200


@pytest.mark.parametrize("unknown", [replace(ASSET, scratch=None), replace(IMAGE, scratch=None)])
def test_costs_keeps_unknown_scratch_distinct_from_transfer(unknown: Need) -> None:
    needs = ordered((BUNDLE, unknown))

    budget = costs(needs)

    assert budget.peak is None
    assert budget.additional is None
    assert budget.transfer == (50 if unknown == replace(ASSET, scratch=None) else 0)


def test_costs_propagates_unknown_size_for_network_effect() -> None:
    missing = Need(
        "runtime", "remote", State.MISSING, Step("pull-image", "remote", access=("network",))
    )

    budget = costs((missing,))

    assert budget.transfer is None
    assert budget.peak is None


@pytest.mark.parametrize(
    "items",
    [
        (IMAGE,),
        (IMAGE, replace(BUNDLE, state=State.DISABLED, proof="")),
        (IMAGE, BUNDLE, replace(IMAGE, scratch=100)),
        (
            IMAGE,
            Need(
                "bundle",
                "manifest",
                State.REQUIRED,
                Step("convert", "manifest", requires=("image",)),
            ),
        ),
    ],
)
def test_ordered_refuses_open_cyclic_or_ambiguous_graph(items: tuple[Need, ...]) -> None:
    with pytest.raises(Problem) as error:
        ordered(items)

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize("state", [State.MISSING, State.INCOMPLETE, State.REQUIRED, State.STALE])
def test_ordered_preserves_missing_prerequisite_without_inventing_effect(state: State) -> None:
    need = Need("tokenizer", "tokenizer", state, reason="Cannot locate", remedy="Select source")

    assert ordered((need,)) == (need,)


@pytest.mark.parametrize("amount", [-1, True, 51])
def test_need_rejects_unproven_partial_size_for_resume(amount: int) -> None:
    with pytest.raises(Problem):
        replace(ASSET, partial=amount)


def test_work_refuses_unbound_dependencies_before_execution() -> None:
    with pytest.raises(Problem):
        Work(Step("convert", "packed", requires=("image",)), ())


def test_work_rejects_receipt_after_input_identity_changes() -> None:
    step = Step("convert", "packed", requires=("image",))
    original = Work(step, (Output("image", "a" * 64),))
    receipt = Output("packed", "c" * 64, original.identity)
    changed = Work(step, (Output("image", "b" * 64),))

    with pytest.raises(Problem) as error:
        changed.require(receipt)

    assert error.value.reason == Reason.CHANGED
