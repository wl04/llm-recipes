from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.removal import HISTORY, request
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.tui.workspaces.manage.selection import guard
from tests.instances.external import External
from tests.instances.test_prepare import selected


def test_guard_refuses_scope_and_revision_changes_in_history_reviews(tmp_path: Path) -> None:
    backend, _ = selected(tmp_path, External())
    snapshot = backend.observe(Workspace.JOBS)
    rows = backend.cleanup().list(HISTORY)
    value = request(HISTORY, tuple(row.key for row in rows))
    review = backend.operations(spawn=lambda *_: None).preview(value, snapshot)
    first, second = review.steps
    fields = dict(first.inputs)
    revision = fields["revision"]
    assert isinstance(revision, int)
    fields["revision"] = revision + 1
    changed = replace(first, inputs=tuple(fields.items()))
    subset = request(HISTORY, (second.target,))
    facts = dict(review.facts)
    facts["request"] = canonical(dict(subset.options))

    guard(snapshot.store, value, rows, review)
    for replacement in (
        replace(review, store="other-store"),
        replace(review, operation="other-operation"),
        replace(review, target="forget"),
        replace(review, facts=tuple(facts.items())),
        replace(review, steps=(first,)),
        replace(review, steps=(changed, second)),
        replace(review, steps=(replace(first, target="unknown"),), blockers=("blocked",)),
    ):
        with pytest.raises(Problem) as error:
            guard(snapshot.store, value, rows, replacement)
        assert error.value.reason == Reason.CHANGED
