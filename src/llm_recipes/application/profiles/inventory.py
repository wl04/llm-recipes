"""Read local profile evidence without probing Docker or loading model files."""

import re
from collections.abc import Iterator

from llm_recipes.application.catalog import Kind, Resources
from llm_recipes.application.contracts import InstanceKey, Job, JobState, Row
from llm_recipes.application.instances import START, STOP
from llm_recipes.domain.contracts import Options, Review, Scalar, canonical
from llm_recipes.domain.json_input import document

from . import decode


def _identity_revision(identity: Scalar) -> int | None:
    if not isinstance(identity, str):
        return None
    revision = document(identity.encode()).get("revision")
    return revision if type(revision) is int else None


def preparation_revision(review: Review) -> int | None:
    if review.operation != "prepare":
        return None
    return _identity_revision(dict(review.facts).get("identity"))


def prepared_profiles(review: Review) -> Iterator[tuple[str, int]]:
    """Include each explicitly reviewed verification target of a shared preparation."""
    revision = preparation_revision(review)
    if revision is None:
        return
    yield review.target, revision
    facts = dict(review.facts)
    for step in review.steps:
        if step.kind != "verify":
            continue
        fields = dict(step.inputs)
        profile_id = fields.get("profile")
        step_revision = fields.get("revision")
        if not isinstance(profile_id, str) or profile_id == review.target:
            continue
        identity = facts.get(f"verify:{profile_id}:identity")
        if type(step_revision) is int and _identity_revision(identity) == step_revision:
            yield profile_id, step_revision


def launched(job: Job) -> InstanceKey | None:
    review = job.review
    if (
        review.operation != START
        or job.state != JobState.SUCCEEDED
        or len(review.steps) != 1
        or review.steps[0].kind != "start"
        or review.steps[0].target != review.target
        or len(job.progress) != 1
        or job.progress[0].state != "succeeded"
    ):
        return None
    receipt, facts = dict(job.progress[0].outputs), dict(review.facts)
    endpoint, daemon = receipt.get("endpoint"), receipt.get("daemon")
    container = receipt.get("container")
    if (
        len(receipt) != len(job.progress[0].outputs)
        or len(facts) != len(review.facts)
        or not isinstance(endpoint, str)
        or not endpoint
        or endpoint != facts.get("endpoint")
        or not isinstance(daemon, str)
        or not daemon
        or daemon != facts.get("daemon")
        or not isinstance(container, str)
        or not re.fullmatch(r"[0-9a-f]{64}", container)
    ):
        return None
    return InstanceKey(endpoint, daemon, container)


def _starts(recent: tuple[Job, ...]) -> tuple[dict[tuple[str, int], Job], dict[str, Job]]:
    stopped = {
        (job.review.store, job.review.target)
        for job in recent
        if job.review.operation == STOP and job.state == JobState.SUCCEEDED
    }
    starts: dict[tuple[str, int], Job] = {}
    outstanding: dict[str, Job] = {}
    for job in recent:
        review = job.review
        if review.operation != START:
            continue
        revision = dict(review.facts).get("profile_revision")
        if type(revision) is not int:
            continue
        if not job.state.terminal:
            outstanding.setdefault(review.target, job)
        starts.setdefault((review.target, revision), job)
    # A confirmed Stop retires that Start, not the history preceding it.
    for target, job in tuple(starts.items()):
        key = launched(job)
        if key and (job.review.store, key.key) in stopped:
            del starts[target]
    return starts, outstanding


def inventory(catalog: Resources, recent: tuple[Job, ...]) -> tuple[Row, ...]:
    records = catalog.list(Kind.PROFILE)
    if not records:
        return ()
    # Recent jobs list active work first, then the latest terminal evidence.
    preparations: dict[tuple[str, int], Job] = {}
    for candidate in recent:
        for target in prepared_profiles(candidate.review):
            preparations.setdefault(target, candidate)
    starts, outstanding = _starts(recent)
    launches = {}
    for item in catalog.list(Kind.INSTANCE):
        raw = document(item.payload.encode())
        launch = raw.get("launch")
        if isinstance(launch, dict):
            launches[item.id] = (raw.get("profile"), launch.get("profile_revision"))
    verified = set()
    for item in catalog.list(Kind.VERIFICATION):
        key = dict(item.inputs).get("instance", "")
        if key in launches:
            verified.add(launches[key])
    rows = []
    for record in records:
        profile = decode(record)
        draft = profile.draft
        model = catalog.get(draft.model)
        release = catalog.get(draft.release)
        runtime = document(release.payload.encode())
        target = profile.id, profile.revision
        job = preparations.get(target)
        start = starts.get(target)
        pending = outstanding.get(profile.id)
        active = job is not None and not job.state.terminal
        state = "Check preparation"
        if job and job.attempt > 1:
            state = f"Retry {job.state}" + ("" if active else " / Check preparation")
        elif job:
            state = (
                "Prepared / recheck at Start"
                if job.state == JobState.SUCCEEDED
                else f"Prepare: {job.state}"
            )
        details: Options = (
            ("settings", canonical(dict(profile.effective))),
            *((("preparation_job", job.id),) if job else ()),
            *((("start_job", start.id),) if start else ()),
            *((("outstanding_start_job", pending.id),) if pending and pending != start else ()),
            ("service", f"127.0.0.1:{draft.port} / {draft.served_id}"),
            ("device", draft.device),
            (
                "verification",
                "Recorded for this revision"
                if (profile.id, profile.revision) in verified
                else "No launch evidence for this revision",
            ),
            ("bundle", str(runtime.get("sha256", "unknown"))),
            *draft.references,
        )
        rows.append(
            Row(
                profile.id,
                str(profile.revision),
                draft.name,
                state,
                f"{model.label} / {runtime.get('family', '?')} {release.label}",
                details,
                ("preparation",) if active else ("prepare", "start"),
            )
        )
    return tuple(rows)
