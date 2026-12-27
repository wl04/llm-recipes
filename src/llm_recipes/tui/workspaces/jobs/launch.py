"""Show Start evidence separately from the outcome of the creation Job."""

from dataclasses import dataclass

from llm_recipes.application.contracts import Job, JobState, Row
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.observations.inspection import Inspection
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.workspaces.instances.evidence import container_state, inference_verification
from llm_recipes.tui.workspaces.instances.identity import Launch
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, launched


@dataclass(frozen=True, slots=True)
class StartProgress:
    job: Job
    state: str
    hint: str
    stage: str
    rows: tuple[tuple[str, str], ...]
    launch: Launch | None = None
    interactive: bool = False

    @property
    def instance_actions(self) -> tuple[str, ...]:
        if not self.launch:
            return ()
        return ("instance", "instance_ready") if self.state == "Ready" else ("instance",)

    @property
    def target(self) -> str:
        facts = dict(self.job.review.facts)
        name = facts.get("profile_name", self.job.review.target)
        return plain(f"{name}  ·  r{facts.get('profile_revision', '?')}")

    @property
    def poll(self) -> bool:
        # The service bounds this state and reports Startup timeout itself.
        return self.state == "Starting" and self.launch is not None


def _matches_review(job: Job, row: Row) -> bool:
    expected, actual = dict(job.review.facts), dict(row.details)
    return (
        actual.get("profile") == job.review.target
        and all(
            expected.get(key) and actual.get(key) == expected[key]
            for key in ("profile_revision", "port", "image", "service", "served_id")
        )
        and row.summary == f"http://127.0.0.1:{expected['port']}/v1"
    )


def _unconfirmed(job: Job, reason: str, *, interactive: bool = False) -> StartProgress:
    return StartProgress(
        job,
        "Unconfirmed",
        "Refresh to check the recorded instance. Do not repeat Start.",
        "Instance not confirmed",
        ((reason, ""),),
        interactive=interactive,
    )


def observe_start(job: Job, commands: JobCommands) -> StartProgress:
    """Read the exact instance only after a successful Start receipt."""
    facts = dict(job.review.facts)
    name = plain(facts.get("profile_name", job.review.target))
    if job.state == JobState.QUEUED:
        return StartProgress(
            job,
            "Queued",
            "Back leaves the job queued.",
            f"Waiting to start {name}",
            (
                ("The launcher accepted the request. No container has started yet.", ""),
                ("Local port", plain(facts.get("port", "unknown"))),
            ),
        )
    if job.state == JobState.UNCERTAIN:
        return StartProgress(
            job,
            "Needs a check",
            "The port stays reserved until the result is known.",
            "The container may already exist",
            (
                ("Docker did not confirm the Start result. Do not repeat Start.", ""),
                ("Host", plain(facts.get("daemon", "unknown"))),
                ("Local port", plain(facts.get("port", "unknown"))),
                ("Original Job", plain(job.id)),
            ),
        )
    if job.state != JobState.SUCCEEDED:
        title, _, hint = STATUS[job.state].partition(" / ")
        detail = next((plain(step.detail) for step in job.progress if step.detail), "")
        return StartProgress(
            job, title, hint.capitalize(), f"Start {name}", ((detail or STATUS[job.state], ""),)
        )
    key = launched(job)
    if not key or not commands.launches:
        return _unconfirmed(job, "Exact launch evidence unavailable.")
    launch = Launch(job.review.store, key)
    try:
        _, row = launch.inspect(commands.launches[0])
    except Problem as error:
        return _unconfirmed(job, explain(error), interactive=error.reason == Reason.INTERACTIVE)
    if not _matches_review(job, row):
        return _unconfirmed(job, "Instance settings do not match the Start review.")
    model = plain(facts["served_id"])
    execution = (("Start job", "Succeeded"), ("Container", container_state(row)))
    verification = ("Inference verification", inference_verification(row))
    if row.state == "Ready":
        if "connect" not in row.actions:
            return _unconfirmed(job, "Expected model advertisement not confirmed.")
        return StartProgress(
            job,
            "Ready",
            "Recommended: View instance. The service stays running when you leave.",
            f"Expected model advertised: {model}",
            ((plain(row.summary), ""), *execution, verification),
            launch,
        )
    if row.state == "Starting":
        return StartProgress(
            job,
            "Starting",
            "Back does not stop the service.",
            f"Waiting for {model}",
            (
                *execution,
                ("Local API", "Waiting…"),
                ("Expected model advertised", "Not yet"),
                verification,
            ),
            launch,
        )
    return StartProgress(
        job,
        plain(row.state),
        "Inspect the instance and its logs. Do not repeat Start.",
        f"Expected model not confirmed: {model}",
        (*execution, ("Expected model advertised", "Not confirmed"), verification),
        launch,
    )


def open_instance[T](screen: Inspection[T], commands: JobCommands, launch: Launch) -> None:
    """Open the exact launch; recheck the origin when the operator returns."""
    from llm_recipes.tui.workspaces.instances.details import InstanceDetails
    from llm_recipes.tui.workspaces.instances.workspace import InstanceWorkspace
    from llm_recipes.tui.workspaces.jobs.detail import return_to_inspection

    if not screen.active or not commands.launches:
        return
    observations, instances = commands.launches
    workspace = InstanceWorkspace(screen.reads, observations, instances, commands)
    focus = screen.focused
    screen.reads.stop()
    details = InstanceDetails(workspace, launch, screen.offline)
    screen.app.push_screen(details, lambda _: return_to_inspection(screen, focus))
