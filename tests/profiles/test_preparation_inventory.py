from dataclasses import replace
from pathlib import Path

from llm_recipes.application.contracts import JobState, Row, Workspace
from llm_recipes.application.profiles import Profile
from llm_recipes.application.profiles.inventory import inventory
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.workspace import Selection
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve
from tests.instances.test_temporary import TwoPorts
from tests.instances.test_verification import API
from tests.runtimes.test_workspace import plan, release_row


def combined(tmp_path: Path) -> tuple[Launcher, Profile, Profile, str]:
    app, first = selected(tmp_path, External())
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api), host=TwoPorts(tmp_path))
    profiles = app.profiles()
    first = profiles.edit(first.id, first.revision, replace(first.draft, name="First"))
    second = profiles.create(replace(first.draft, name="Second", port=5201))
    runtimes = app.runtimes()
    release = release_row(runtimes)
    consumers = {item.id: item for item in release.profiles}
    choice = Selection(release, Strategy.BUILD, (consumers[first.id], consumers[second.id]))
    review = plan(runtimes, app, choice)
    assert review.target == first.id
    return app, first, second, approve(app, review, "both")


def rows(app: Launcher) -> dict[str, Row]:
    return {row.key: row for row in app.observe(Workspace.PROFILES).rows}


def test_inventory_links_both_revisions_until_combined_preparation_finishes(tmp_path: Path) -> None:
    app, first, second, job = combined(tmp_path)
    unrelated = app.profiles().create(replace(second.draft, name="Unselected"))

    queued = rows(app)

    for profile in (first, second):
        assert queued[profile.id].actions == ("preparation",)
        assert dict(queued[profile.id].details)["preparation_job"] == job
    assert queued[unrelated.id].actions == ("prepare", "start")
    assert "preparation_job" not in dict(queued[unrelated.id].details)

    result = app.run_worker(job, 1)
    finished = rows(app)

    assert result.state == JobState.SUCCEEDED, result.progress
    for profile in (first, second):
        assert finished[profile.id].actions == ("prepare", "start")
        assert "Prepared" in finished[profile.id].state
    assert "Prepared" not in finished[unrelated.id].state


def test_inventory_unlinks_only_the_edited_revision_during_combined_preparation(
    tmp_path: Path,
) -> None:
    app, first, second, job = combined(tmp_path)
    assert dict(rows(app)[second.id].details)["preparation_job"] == job

    app.profiles().edit(second.id, second.revision, replace(second.draft, name="Changed"))
    observed = rows(app)

    assert observed[second.id].actions == ("prepare", "start")
    assert "preparation_job" not in dict(observed[second.id].details)
    assert observed[first.id].actions == ("preparation",)
    assert dict(observed[first.id].details)["preparation_job"] == job


def test_inventory_shows_retry_not_prepared_when_secondary_verification_is_retried(
    tmp_path: Path,
) -> None:
    app, _, second, job = combined(tmp_path)

    def wrong_model(port: int, path: str, body: bytes) -> bytes:
        if port == second.draft.port:
            return b'{"data":[{"id":"wrong"}]}'
        return app.verifier.request(port, path, body)

    failed = replace(app, verifier=Verifier(wrong_model)).run_worker(job, 1)
    assert failed.state == JobState.FAILED, failed.progress
    retry = app.operations().retry_failed(job, failed.revision)
    retry_id = approve(app, retry, "retry")
    queued = rows(app)[second.id]
    assert queued.actions == ("preparation",)
    assert dict(queued.details)["preparation_job"] == retry_id

    result = app.run_worker(retry_id, 1)
    finished = rows(app)[second.id]

    assert result.state == JobState.SUCCEEDED, result.progress
    assert finished.actions == ("prepare", "start")
    assert "Retry succeeded" in finished.state
    assert "Check preparation" in finished.state
    assert "Prepared" not in finished.state


def test_inventory_requires_both_secondary_identity_and_matching_verification_step(
    tmp_path: Path,
) -> None:
    app, _, second, job = combined(tmp_path)
    result = app.run_worker(job, 1)
    assert result.state == JobState.SUCCEEDED, result.progress
    review = result.review
    identity = f"verify:{second.id}:identity"
    remaining = tuple(pair for pair in review.facts if pair[0] != identity)
    (verification,) = [
        step for step in review.steps if dict(step.inputs).get("profile") == second.id
    ]
    other_steps = tuple(step for step in review.steps if step != verification)
    stale = replace(verification, inputs=tuple(dict(verification.inputs, revision=2).items()))

    for incomplete in (
        replace(review, operation="runtimes.build"),
        replace(review, steps=other_steps),
        replace(review, steps=(*other_steps, stale)),
        replace(review, facts=remaining),
        replace(review, facts=(*remaining, (identity, '{"revision":true}'))),
    ):
        observed = inventory(app.profiles().catalog, (replace(result, review=incomplete),))
        row = next(item for item in observed if item.key == second.id)
        assert "preparation_job" not in dict(row.details)
        assert "Prepared" not in row.state
