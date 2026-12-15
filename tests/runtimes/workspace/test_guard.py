from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.runtimes.workspace import Selection
from llm_recipes.domain.contracts import Problem, Reason
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.runtimes.test_workspace import plan, release_row, workspace


@pytest.mark.parametrize("kind", ["build-image", "convert", "verify"])
def test_guard_refuses_substituted_release_even_with_same_review_identity(
    tmp_path: Path, kind: str
) -> None:
    app, _ = selected(tmp_path, External())
    service = workspace(app)
    row = release_row(service)
    choice = Selection(row, profiles=row.profiles)
    review = plan(service, app, choice)
    step = next(step for step in review.steps if step.kind == kind)
    inputs = {**dict(step.inputs), "release_id": "another-release"}
    substitute = replace(step, inputs=tuple(inputs.items()))
    steps = tuple(substitute if item == step else item for item in review.steps)

    with pytest.raises(Problem) as error:
        service.guard(choice, replace(review, steps=steps))

    assert error.value.reason == Reason.CHANGED


def test_guard_refuses_unselected_runtime_for_a_conversion(tmp_path: Path) -> None:
    app, _ = selected(tmp_path, External())
    service = workspace(app)
    row = release_row(service)
    choice = Selection(row, profiles=row.profiles)
    review = plan(service, app, choice)
    pull, build, convert, verify = review.steps
    changed = replace(convert, requires=(convert.requires[0], "different-installation"))

    with pytest.raises(Problem) as error:
        service.guard(choice, replace(review, steps=(pull, build, changed, verify)))

    assert error.value.reason == Reason.CHANGED
