from dataclasses import replace

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import InstanceKey, JobState, Progress
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.database.jobs import Jobs
from tests.database.test_jobs import jobs as jobs

GPU = "gpu:cpu:0000:01:00.0"
SERVICE = "a" * 64
INSTANCE = InstanceKey("unix:///run/docker.sock", "daemon-a", "b" * 64)
PORT = 5190


@pytest.fixture
def start(jobs: Jobs) -> Review:
    store = jobs.store.identity()
    Catalog(jobs.store, store).publish((Resource("model", Kind.VARIANT, "pin", "{}"),))
    step = Step(
        "start",
        "desk",
        (
            ("service", SERVICE),
            ("device", GPU),
            ("port", PORT),
            ("endpoint", INSTANCE.endpoint),
            ("daemon", INSTANCE.daemon),
            ("references", canonical({"model": "model"})),
            ("image", "sha256:" + "c" * 64),
            ("profile_revision", 1),
            ("served_id", "local"),
            ("profile_name", "Desktop"),
        ),
        access=("docker", "gpu"),
    )
    return Review(store, "instances.start", "desk", (step,), claims=(GPU, f"port:{PORT}"))


def begin(jobs: Jobs, review: Review, submission: str = "start") -> tuple[str, str]:
    receipt, _ = jobs.submit(review, submission)
    assert jobs.claim(receipt.job_id, 1, "worker", review.digest)
    intent = jobs.begin(receipt.job_id, "worker", 0)
    assert intent is not None
    return receipt.job_id, intent


def proof(intent: str, instance: InstanceKey = INSTANCE) -> Options:
    return (
        ("intent", intent),
        ("endpoint", instance.endpoint),
        ("daemon", instance.daemon),
        ("container", instance.container),
        ("started_at", 100.0),
    )


@pytest.mark.parametrize("reconcile", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_start_transfers_live_claims_and_pins_even_after_clear_or_late_cancellation(
    jobs: Jobs,
    start: Review,
    reconcile: bool,
    cancel: bool,
) -> None:
    key, token = begin(jobs, start)
    if cancel:
        jobs.cancel(key, jobs.inspect_job(key).revision)
    receipt = Progress("succeeded", outputs=proof(token))

    if reconcile:
        blocked = jobs.finish(key, "worker", token, Progress("uncertain"))
        finished = jobs.reconcile(key, blocked.revision, lambda step, intent: receipt)
    else:
        finished = jobs.finish(key, "worker", token, receipt)

    assert finished.state == JobState.SUCCEEDED
    jobs.clear(key, finished.revision)
    endpoints = Endpoints(jobs.store)
    assert endpoints.list()[0].identity == INSTANCE
    catalog = Catalog(jobs.store, start.store)
    saved = catalog.get(INSTANCE.key)
    assert saved.kind == Kind.INSTANCE
    assert catalog.consumers("model") == (saved,)
    other = Review(start.store, "prepare", "next", (Step("convert", "other"),), claims=(GPU,))
    with pytest.raises(Problem) as conflict:
        jobs.submit(other, "competing")
    assert conflict.value.reason == Reason.CONFLICT
    endpoints.stopped(PORT, INSTANCE, endpoints.begin_stop(PORT, INSTANCE))
    assert jobs.submit(other, "competing")[1]


@pytest.mark.parametrize("fault", ["intent", "daemon", "endpoint", "short", "missing"])
def test_start_preserves_claims_without_exact_receipt(
    jobs: Jobs,
    start: Review,
    fault: str,
) -> None:
    key, token = begin(jobs, start)
    outputs = {
        "intent": proof("foreign"),
        "daemon": proof(token, replace(INSTANCE, daemon="other")),
        "endpoint": proof(token, replace(INSTANCE, endpoint="other")),
        "short": proof(token, replace(INSTANCE, container="b")),
        "missing": (),
    }[fault]

    result = jobs.finish(key, "worker", token, Progress("succeeded", outputs=outputs))

    assert result.state == JobState.UNCERTAIN
    assert not Endpoints(jobs.store).list()
    with pytest.raises(Problem):
        jobs.submit(start, "conflict")
    recovered = jobs.reconcile(
        key,
        result.revision,
        lambda step, intent: Progress("succeeded", outputs=proof(intent)),
    )
    assert recovered.state == JobState.SUCCEEDED


def test_start_reuses_only_the_exact_bound_service_and_excludes_release(
    jobs: Jobs,
    start: Review,
) -> None:
    endpoints = Endpoints(jobs.store)
    previous = replace(INSTANCE, container="d" * 64)
    endpoints.attach(PORT, SERVICE, previous, endpoints.reserve(PORT, SERVICE))
    endpoints.confirm(PORT, endpoints.edit(PORT, SERVICE, "pi", "", "pin"), "pin")
    endpoints.stopped(PORT, previous, endpoints.begin_stop(PORT, previous))
    wrong = replace(
        start.steps[0],
        inputs=tuple(
            {
                **dict(start.steps[0].inputs),
                "service": "e" * 64,
            }.items()
        ),
    )
    with pytest.raises(Problem):
        jobs.submit(replace(start, steps=(wrong,)), "wrong")

    key, token = begin(jobs, start)

    with pytest.raises(Problem):
        endpoints.edit(PORT, SERVICE, "pi", "pin", "")
    result = jobs.finish(key, "worker", token, Progress("succeeded", outputs=proof(token)))
    assert result.state == JobState.SUCCEEDED
    assert endpoints.list()[0].clients == ("pi",)
    assert endpoints.list()[0].identity == INSTANCE


def stop_review(jobs: Jobs, start: Review) -> Review:
    key, token = begin(jobs, start)
    jobs.finish(key, "worker", token, Progress("succeeded", outputs=proof(token)))
    return Review(
        start.store,
        "instances.stop",
        INSTANCE.key,
        (Step("stop", INSTANCE.key, (("port", PORT), ("service", SERVICE), ("revision", "1"))),),
        claims=(f"instance:{INSTANCE.key}",),
    )


@pytest.mark.parametrize("stopping", [False, True])
def test_finish_releases_only_operation_claims_when_cancelled_before_dispatch(
    jobs: Jobs,
    start: Review,
    stopping: bool,
) -> None:
    request = stop_review(jobs, start) if stopping else start
    key, intent = begin(jobs, request, "refused")
    jobs.cancel(key, jobs.inspect_job(key).revision)

    result = jobs.finish(key, "worker", intent, Progress("failed", "Precondition refused"))

    assert result.state == JobState.CANCELLED
    endpoints = Endpoints(jobs.store).list()
    if stopping:
        assert endpoints[0].identity == INSTANCE
        assert not endpoints[0].intent
    else:
        assert not endpoints
        assert jobs.submit(start, "again")[1]


@pytest.mark.parametrize("purpose", ["verify", "benchmark"])
def test_stop_excludes_live_leases_before_admission_and_after_intent(
    jobs: Jobs, start: Review, purpose: str
) -> None:
    stop = stop_review(jobs, start)
    endpoints = Endpoints(jobs.store)
    lease = endpoints.borrow(PORT, INSTANCE, purpose)

    with pytest.raises(Problem) as blocked:
        jobs.submit(stop, "held")
    assert blocked.value.reason == Reason.BLOCKED
    endpoints.finish(lease, INSTANCE)
    key, intent = begin(jobs, stop, "stop")

    with pytest.raises(Problem):
        endpoints.borrow(PORT, INSTANCE, purpose)
    assert endpoints.list()[0].intent == f"stop:{intent}"
    complete = Progress("succeeded", outputs=(("intent", intent), ("stopped", INSTANCE.key)))
    assert jobs.finish(key, "worker", intent, complete).state == JobState.SUCCEEDED
    assert not endpoints.list()


def test_stop_blocks_before_dispatch_if_lease_acquired_after_admission(
    jobs: Jobs, start: Review
) -> None:
    stop = stop_review(jobs, start)
    receipt, _ = jobs.submit(stop, "held")
    assert jobs.claim(receipt.job_id, 1, "worker", stop.digest)
    endpoints = Endpoints(jobs.store)
    lease = endpoints.borrow(PORT, INSTANCE, "verify")

    assert jobs.begin(receipt.job_id, "worker", 0) is None

    assert jobs.inspect_job(receipt.job_id).state == JobState.BLOCKED
    assert endpoints.list()[0].leases == (lease,)
    assert not endpoints.list()[0].intent


def test_stop_requires_verified_exit_of_original_instance_after_interruption(
    jobs: Jobs,
    start: Review,
) -> None:
    stop = stop_review(jobs, start)
    key, intent = begin(jobs, stop, "stop")
    endpoints = Endpoints(jobs.store)
    jobs.cancel(key, jobs.inspect_job(key).revision)
    pending = jobs.finish(key, "worker", intent, Progress("uncertain"))
    wrong = Progress("succeeded", outputs=(("intent", intent), ("stopped", "replacement")))

    unresolved = jobs.reconcile(key, pending.revision, lambda step, token: wrong)

    assert unresolved.state == JobState.UNCERTAIN
    assert endpoints.list()[0].identity == INSTANCE
    assert endpoints.list()[0].intent == f"stop:{intent}"
    exact = Progress("succeeded", outputs=(("intent", intent), ("stopped", INSTANCE.key)))
    result = jobs.reconcile(key, unresolved.revision, lambda step, token: exact)
    assert result.state == JobState.SUCCEEDED
    assert not endpoints.list()
    assert jobs.submit(start, "restart")[1]
