"""Read evidence for one saved profile without admitting or resuming work."""

from dataclasses import dataclass

from llm_recipes.application.contracts import Job, JobState, Request, Row, Snapshot, Workspace
from llm_recipes.application.instances import START
from llm_recipes.application.profiles import Profile
from llm_recipes.application.profiles.inventory import prepared_profiles
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.reviews.view import StartPreview
from llm_recipes.tui.workspaces.instances.identity import identity
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, checked
from llm_recipes.tui.workspaces.jobs.launch import StartProgress, observe_start
from llm_recipes.tui.workspaces.profiles.launch import (
    assess_start,
    guard_preparation,
    preview_start,
)


@dataclass(frozen=True, slots=True)
class Decision:
    prepare: BuildPreview | None = None
    start: StartPreview | None = None
    job: Job | None = None
    progress: StartProgress | None = None
    live: Row | None = None
    problem: Problem | None = None


def _guard(snapshot: Snapshot, scope: Workspace, store: str) -> None:
    if snapshot.problem:
        raise Problem(snapshot.problem, " ".join(snapshot.blockers) or "Observation unavailable")
    if snapshot.scope != scope or snapshot.store != store or not snapshot.fresh:
        raise Problem(Reason.CHANGED, "Observation changed or stale. Refresh and check again.")


def _jobs(commands: JobCommands, store: str, row: Row) -> tuple[Job, ...]:
    details = dict(row.details)
    jobs = []
    for field in ("outstanding_start_job", "start_job", "preparation_job"):
        if field not in details:
            continue
        key = details[field]
        if not isinstance(key, str) or not key:
            raise Problem(Reason.INVALID, "Missing profile job identity")
        job = checked(commands.operations.inspect_job(key), Target(store, key, ""))
        review = job.review
        if field == "preparation_job":
            matches = any(
                target == row.key and str(revision) == row.revision
                for target, revision in prepared_profiles(review)
            )
        else:
            revision = dict(review.facts).get("profile_revision")
            matches = (
                review.operation == START
                and review.target == row.key
                and type(revision) is int
                and (
                    str(revision) == row.revision
                    if field == "start_job"
                    else not job.state.terminal and str(revision) != row.revision
                )
            )
        if not matches:
            raise Problem(Reason.CHANGED, "Profile job changed. Refresh profiles.")
        jobs.append(job)
    return tuple(jobs)


def _live(commands: JobCommands, store: str, profile: Profile) -> Row | None:
    if not commands.launches:
        return None
    instances = commands.launches[0].observe(Workspace.INSTANCES)
    _guard(instances, Workspace.INSTANCES, store)
    match = None
    for row in instances.rows:
        facts = dict(row.details)
        if facts.get("profile") != profile.id:
            continue
        revision = facts.get("profile_revision")
        if type(revision) is not int:
            raise Problem(Reason.CHANGED, "Cannot confirm the launched profile revision")
        if revision != profile.revision:
            continue
        if (
            match is not None
            or not identity(row)
            or facts.get("port") != profile.draft.port
            or facts.get("served_id") != profile.draft.served_id
            or row.summary != f"http://127.0.0.1:{profile.draft.port}/v1"
            or (row.state == "Ready") != ("connect" in row.actions)
        ):
            raise Problem(Reason.CHANGED, "Cannot confirm the exact profile launch")
        match = row
    return match


def inspect_profile(
    commands: JobCommands, runtimes: RuntimeWorkspace, snapshot: Snapshot, row: Row
) -> Decision:
    """Prefer outstanding work and observed launches to a new prerequisite or Start review."""
    failed = None
    try:
        _guard(snapshot, Workspace.PROFILES, runtimes.materials.models.store)
        if row not in snapshot.rows:
            raise Problem(Reason.CHANGED, "Profile selection changed. Refresh profiles.")
        jobs = _jobs(commands, snapshot.store, row)
        for job in jobs:
            if not job.state.terminal:
                progress = observe_start(job, commands) if job.review.operation == START else None
                return Decision(job=job, progress=progress)
        for job in jobs:
            if job.review.operation == START and job.state == JobState.SUCCEEDED:
                return Decision(job=job, progress=observe_start(job, commands))
        latest = max(jobs, key=lambda job: job.ended_at or 0, default=None)
        if latest and latest.state == JobState.FAILED:
            failed = latest
        profile = runtimes.profiles.get(row.key)
        if profile.id != row.key or str(profile.revision) != row.revision:
            raise Problem(Reason.CHANGED, "Profile revision changed. Return and refresh profiles.")
        live = _live(commands, snapshot.store, profile)
        if live:
            return Decision(live=live)
        review = commands.operations.preview(Request("prepare", row.key), snapshot)
        guard_preparation(Target(snapshot.store, row.key, row.revision), review)
        if review.steps:
            platform = runtimes.materials.release(profile.draft.release).platform
            build = runtimes.observe_build(review, platform)
            if build.review != review:
                raise Problem(Reason.CHANGED, "Preparation review changed during inspection")
            return Decision(prepare=build, job=failed)
        if review.blockers:
            return Decision(prepare=BuildPreview(review), job=failed)
        if not commands.profiles:
            raise Problem(Reason.UNAVAILABLE, "Profile assessment unavailable")
        launch = preview_start(commands, snapshot, row)
        return Decision(start=assess_start(commands.profiles, launch, profile, row), job=failed)
    except Problem as error:
        return Decision(problem=error, job=failed)
