"""Read local profile evidence without probing Docker or loading model files."""

from llm_recipes.application.catalog import Kind, Resources
from llm_recipes.application.contracts import Job, JobState, Row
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


def _preparations(recent: tuple[Job, ...]) -> dict[tuple[str, int], Job]:
    # Recent jobs list active work first, then the latest terminal evidence.
    jobs: dict[tuple[str, int], Job] = {}
    for job in recent:
        review = job.review
        revision = preparation_revision(review)
        if revision is None:
            continue
        jobs.setdefault((review.target, revision), job)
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
                jobs.setdefault((profile_id, step_revision), job)
    return jobs


def inventory(catalog: Resources, recent: tuple[Job, ...]) -> tuple[Row, ...]:
    records = catalog.list(Kind.PROFILE)
    if not records:
        return ()
    preparations = _preparations(recent)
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
        job = preparations.get((profile.id, profile.revision))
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
