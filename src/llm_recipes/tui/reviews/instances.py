"""Decision facts and journal evidence for one previously observed launch."""

from dataclasses import dataclass

from llm_recipes.application.contracts import Job, JobState, Row
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.workspaces.jobs.presentation import STATUS


@dataclass(frozen=True, slots=True)
class InstancePanel:
    state: str
    caption: str
    rows: tuple[str, ...]
    hint: str
    tone: str = "normal"


def _reservation(row: Row) -> str:
    observed = dict(row.details)
    port = observed.get("port", "unknown")
    if observed.get("pi_managed") is True:
        return plain(f"Port {port} stays reserved for Pi.")
    if observed.get("pi_managed") is False:
        return plain(f"No managed reservation observed on port {port}.")
    return "Reservation unknown. Managed endpoints stay reserved."


def instance_delta(previous: Review, current: Review) -> tuple[str, ...]:
    before = dict(previous.facts)
    after = dict(current.facts)
    changes = [
        plain(key.replace("_", " "))
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    ]
    summary = "Changed: " + ", ".join(changes) if changes else "Plan changed"
    if after.get("before") and "before" in changes:
        summary += plain(f"\nProvider fingerprint: {after['before']}")
    return (summary + ". Full comparison in Details.",)


def _access(review: Review) -> str:
    labels = {"docker": "Docker", "cached": "cached sudo", "gpu": "GPU"}
    access = dict.fromkeys(item for step in review.steps for item in step.access)
    summary = ", ".join(labels.get(item, item.replace("-", " ")) for item in access)
    return "Access: " + (plain(summary) or "unknown")


def instance_decision(row: Row, review: Review) -> InstancePanel:
    facts = dict(review.facts)
    observed = dict(row.details)
    if review.operation == "instances.verify":
        model = plain(facts.get("served_id", "unknown"))
        return InstancePanel(
            "Review",
            "Verify inference",
            (
                f"Send one fixed local text request to {model}.",
                "Uses this instance exclusively. Stop and Benchmark must wait.",
                f"This does not test image input, tools or streaming.\n{_access(review)}",
            ),
            "The service stays running. This is not a benchmark.",
        )
    if review.operation == "instances.stop":
        model = plain(observed.get("served_id", "unknown"))
        exited = row.state == "Exited"
        consequence = (
            f"Requests to {model} will be interrupted if the container restarts."
            if exited
            else f"Requests to {model} will be interrupted. No active test holds it."
        )
        if "changes" in facts:
            consequence = plain(facts["changes"]) + "\n" + consequence
        return InstancePanel(
            "Confirm stop",
            plain(f"Stop {row.label} on {observed['daemon']}?"),
            (
                f"{consequence}\n{_reservation(row)}\n"
                "The profile, model and image stay on disk.\n"
                f"{_access(review)}\n{plain(observed['endpoint'])}\n{plain(observed['container'])}",
            ),
            "No work submitted. Back leaves the instance unchanged."
            if exited
            else "No work submitted. Back keeps the instance running.",
            "warning",
        )
    return InstancePanel(
        "Review",
        "Configure Pi  ·  models.json",
        (
            plain(facts.get("changes", "Provider change unavailable")),
            "Other providers stay intact. A private backup protects existing files.",
            plain(f"Port {observed.get('port', 'unknown')} stays reserved for Pi after Stop.")
            + "\n"
            + _access(review),
        ),
        "Back leaves Pi unchanged. No inference or tool calls.",
    )


def instance_progress(row: Row, job: Job, *, local: bool) -> InstancePanel:
    review = job.review
    facts = dict(review.facts)
    model = plain(dict(row.details).get("served_id", "unknown"))
    operation = review.operation
    step = job.progress[0] if len(job.progress) == 1 else None
    identity = plain(f"Job: {job.id}")
    if job.state == JobState.SUCCEEDED:
        outputs = dict(step.outputs) if step and step.state == "succeeded" else {}
        if operation == "instances.stop" and outputs.get("stopped") == row.key:
            return InstancePanel(
                "Stopped",
                plain(f"{row.label} stopped"),
                (_reservation(row), "Check reservations in Manage endpoints."),
                "The container exit was confirmed.",
            )
        if operation == "instances.verify" and (
            outputs.get("model") == outputs.get("inference") == "passed"
        ):
            return InstancePanel(
                "Passed",
                "Inference passed",
                (
                    f"API model ID   {model}",
                    "Response       Text received",
                    "Other checks   Not requested",
                ),
                "Fixed text check only. Back refreshes the instance.",
                "success",
            )
        if operation == "clients.pi" and outputs.get("applied") is True:
            return InstancePanel(
                "Configured",
                "Pi configured",
                (
                    plain(facts.get("changes", "Provider updated")),
                    "Tool use was not tested.",
                    identity,
                ),
                "Back returns to the connection.",
                "success",
            )
        return InstancePanel(
            "Check job", "Outcome not confirmed", (identity,), "View job for evidence.", "warning"
        )
    action = {
        "instances.verify": "Verify inference",
        "instances.stop": "Stop instance",
        "clients.pi": "Configure Pi",
    }[operation]
    state, _, hint = STATUS[job.state].partition(" / ")
    tone = "warning"
    if job.state in (JobState.QUEUED, JobState.RUNNING):
        hint = "Back hides progress without cancelling the job."
        if local:
            hint = "Keep the launcher open. Back only hides progress."
        tone = "active"
    elif job.state == JobState.FAILED:
        tone = "failed"
    detail = plain(step.detail) if step and step.detail else STATUS[job.state]
    return InstancePanel(state, action, (f"API model ID   {model}", detail, identity), hint, tone)
