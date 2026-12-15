"""Strata conversion approvals and receipts from the G3 launcher (89dad66)."""

from dataclasses import asdict, replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import InstanceKey, JobState, Progress, Request
from llm_recipes.application.profiles import Profile
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.preparation import Output, Work
from llm_recipes.infrastructure.database.endpoints import Endpoints
from tests.instances.external import IMAGE, External
from tests.instances.test_lifecycle import ready, start
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview


def g3_approval(app: Launcher, profile: Profile) -> tuple[Review, Work]:
    draft = profile.draft
    build = preview(app, Request("runtimes.build", draft.release))
    built = app.run_worker(approve(app, build, "build"), 1)
    assert built.state == JobState.SUCCEEDED
    installation = built.review.steps[-1].target
    producer = str(dict(built.progress[-1].outputs)["producer"])
    image = Output(installation, IMAGE.removeprefix("sha256:"), producer)
    runtime = app.runtime(app.materials(app.store.identity()))
    selection = runtime.select(profile.id)
    (pack,) = selection.plan.conversions
    source = Output(draft.model, digest(asdict(selection.inputs.variant)))
    slot = digest(("conversion", installation, source.key, pack.key))
    step = Step(
        "convert",
        slot,
        (
            ("engine", canonical(asdict(selection.engine))),
            ("bundle", selection.inputs.bundle.sha256),
            ("release_id", draft.release),
            ("role", "pack"),
            ("conversion", pack.key),
            ("compat_bf16", dict(profile.effective)["compat_bf16"]),
            ("argv", canonical(pack.argv)),
            ("outputs", canonical(pack.outputs)),
            ("inputs", '["model.gguf"]'),
        ),
        (source.key, installation),
        size=pack.size,
        access=("docker", "network-none"),
        allow_reuse=True,
    )
    # Only the conversion slot and step vary in this single-producer review.
    review = preview(app, Request("prepare", profile.id))
    (current,) = review.steps
    facts = tuple(
        (key, str(value).replace(current.target, slot) if key == "resources" else value)
        for key, value in review.facts
    )
    claims = tuple(sorted(claim.replace(current.target, slot) for claim in review.claims))
    return replace(review, steps=(step,), facts=facts, claims=claims), Work(step, (source, image))


def begin_conversion(app: Launcher, review: Review) -> tuple[str, str]:
    job = app.jobs.admit(review, "prepare").job_id
    assert app.jobs.claim(job, 1, "worker", review.digest)
    intent = app.jobs.begin(job, "worker", 0)
    assert intent
    return job, intent


def test_resume_preserves_approval_when_strata_pack_is_queued(tmp_path: Path) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    review, work = g3_approval(app, profile)
    job = app.jobs.admit(review, "queued").job_id
    scope = '{"daemon":"daemon-a","endpoint":"unix:///var/run/docker.sock"}'
    producer = replace(work.step, inputs=(("engine", scope), *work.step.inputs[1:]))

    queued = app.operations(spawn=lambda *_: None).resume(job, 1)
    result = app.run_worker(job, queued.revision)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert result.review.digest == review.digest
    receipt = dict(result.progress[0].outputs)
    assert receipt["slot"] == work.step.target
    assert receipt["producer"] == digest(asdict(Work(producer, work.inputs)))
    assert run.effects == ["pull", "build", "create", "start"]


def test_start_reuses_pack_and_endpoint_when_strata_receipt_is_published(tmp_path: Path) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    review, work = g3_approval(app, profile)
    job, intent = begin_conversion(app, review)
    output = app.runtime(app.materials(review.store)).native.run(work, intent)
    app.jobs.finish(job, "worker", intent, Progress("succeeded", outputs=output.receipt()))
    draft = profile.draft
    refs = dict(draft.references, installation=work.inputs[1].key)
    refs["conversion:pack"] = work.step.target
    service = digest(
        (draft.served_id, IMAGE, profile.effective, refs, [(work.step.target, output.proof)])
    )
    endpoints = Endpoints(app.store)
    old = InstanceKey("unix:///var/run/docker.sock", "daemon-a", "a" * 64)
    port = draft.port
    endpoints.attach(port, service, old, endpoints.reserve(port, service))
    endpoints.confirm(port, endpoints.edit(port, service, "client", "", "bound"), "bound")
    endpoints.stopped(port, old, endpoints.begin_stop(port, old))

    resumed = replace(app, verifier=Verifier(ready))
    assert not preview(resumed, Request("prepare", profile.id)).steps
    instance = start(resumed, profile)

    (endpoint,) = endpoints.list()
    assert endpoint.service == service
    assert endpoint.identity == instance
    assert endpoint.clients == ("client",)
    assert run.effects == ["pull", "build", "create", "start", "create", "start"]


def test_reconcile_publishes_existing_pack_when_converter_exit_was_lost(tmp_path: Path) -> None:
    run = External(lost="wait")
    app, profile = selected(tmp_path, run)
    profile = app.profiles().edit(
        profile.id, 1, replace(profile.draft, settings=(("compat_bf16", False),))
    )
    review, work = g3_approval(app, profile)
    job, intent = begin_conversion(app, review)
    with pytest.raises(Problem) as lost:
        app.runtime(app.materials(review.store)).native.run(work, intent)
    assert lost.value.reason == Reason.UNCERTAIN
    pending = app.jobs.inspect_job(job)
    effects = list(run.effects)

    result = app.operations().reconcile(job, pending.revision)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert dict(result.progress[0].outputs)["producer"] == work.identity
    assert not preview(app, Request("prepare", profile.id)).steps
    assert run.effects == effects
