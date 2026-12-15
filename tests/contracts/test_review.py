from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from llm_recipes.domain.contracts import Problem, Reason, Review, Step, digest


def build() -> Review:
    return Review("store", "build", "strata", (Step("build", "image"),), claims=("image:abc",))


@settings(max_examples=40, derandomize=True, database=None)
@given(st.integers(min_value=1, max_value=2**31))
def test_digest_changes_when_effect_cost_changes(size: int) -> None:
    review = build()
    changed = replace(review, steps=(Step("build", "image", size=size),))

    assert changed.digest != review.digest
    assert replace(review, warnings=("presentation",)).digest == review.digest


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_digest_rejects_nonfinite_inputs_before_approval(value: float) -> None:
    with pytest.raises(ValueError, match="JSON"):
        digest(value)


def test_approval_refuses_foreign_authority_when_digest_matches() -> None:
    review = build()

    with pytest.raises(Problem) as failure:
        review.require("different", review.digest)

    assert failure.value.reason == Reason.CONFLICT


def test_approval_refuses_broader_scope_when_verification_added() -> None:
    review = build()
    changed = replace(review, steps=(*review.steps, Step("verify", "profile")))

    with pytest.raises(Problem) as failure:
        changed.require("store", review.digest)

    assert failure.value.reason == Reason.CHANGED


def test_approval_refuses_blocked_action_with_exact_digest() -> None:
    review = replace(build(), blockers=("unverified bundle",))

    with pytest.raises(Problem) as failure:
        review.require("store", review.digest)

    assert failure.value.reason == Reason.BLOCKED


def test_approval_refuses_network_work_in_offline_mode() -> None:
    review = replace(build(), offline=True, steps=(Step("pull", "image", access=("network",)),))

    with pytest.raises(Problem, match="offline"):
        review.require("store", review.digest)


@pytest.mark.parametrize("facts", [(("a", 1), ("a", 2)), (("a", float("nan")),)])
def test_review_refuses_ambiguous_material_facts(facts: tuple[tuple[str, float], ...]) -> None:
    with pytest.raises(Problem, match="Invalid material"):
        replace(build(), facts=facts)


def test_review_refuses_duplicate_resource_claims() -> None:
    with pytest.raises(Problem, match="claim"):
        replace(build(), claims=("gpu:a", "gpu:a"))
