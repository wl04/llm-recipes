"""Read local profile evidence without probing Docker or loading model files."""

from llm_recipes.application.catalog import Kind, Resources
from llm_recipes.application.contracts import Job, JobState, Row
from llm_recipes.domain.contracts import Options, Review, canonical
from llm_recipes.domain.json_input import document

from . import Profile, decode


def preparation_revision(review: Review) -> int | None:
    identity = dict(review.facts).get("identity")
    if review.operation != "prepare" or not isinstance(identity, str):
        return None
    revision = document(identity.encode()).get("revision")
    return revision if type(revision) is int else None


def _preparation(profile: Profile, recent: tuple[Job, ...]) -> Job | None:
    return next(
        (
            job
            for job in recent
            if job.review.target == profile.id
            and preparation_revision(job.review) == profile.revision
        ),
        None,
    )


def inventory(catalog: Resources, recent: tuple[Job, ...]) -> tuple[Row, ...]:
    records = catalog.list(Kind.PROFILE)
    if not records:
        return ()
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
        job = _preparation(profile, recent)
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
