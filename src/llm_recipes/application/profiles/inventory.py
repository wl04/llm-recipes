"""Read local profile evidence without probing Docker or loading model files."""

from llm_recipes.application.catalog import Kind, Resources
from llm_recipes.application.contracts import Job, JobState, Row
from llm_recipes.domain.contracts import Options, canonical
from llm_recipes.domain.json_input import document

from . import Profile, decode


def _preparation(profile: Profile, recent: tuple[Job, ...]) -> str:
    for job in recent:
        review = job.review
        if review.operation != "prepare" or review.target != profile.id:
            continue
        identity = dict(review.facts).get("identity")
        if not isinstance(identity, str):
            continue
        revision = document(identity.encode()).get("revision")
        if type(revision) is int and revision == profile.revision:
            if job.state == JobState.SUCCEEDED:
                return "Prepared / recheck at Start"
            return f"Prepare: {job.state}"
    return "Check preparation"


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
        details: Options = (
            ("settings", canonical(dict(profile.effective))),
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
                _preparation(profile, recent),
                f"{model.label} / {runtime.get('family', '?')} {release.label}",
                details,
                ("prepare", "start"),
            )
        )
    return tuple(rows)
