"""Display job journal evidence without inferring outcomes from elapsed time."""

import re
from datetime import UTC, datetime

from llm_recipes.application.contracts import InstanceKey, Job, JobState, Progress, Receipt, Row
from llm_recipes.domain.contracts import Step
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.reviews.submission import submission_identity

STATUS = {
    JobState.QUEUED: "Queued / waiting for a worker",
    JobState.RUNNING: "Running / see current step",
    JobState.BLOCKED: "Blocked / check prerequisites",
    JobState.CANCELLING: "Cancellation requested / stop not yet confirmed",
    JobState.UNCERTAIN: "Effects uncertain / reconcile before retry",
    JobState.CANCELLED: "Cancelled / completed effects remain",
    JobState.FAILED: "Failed / inspect individual results",
    JobState.SUCCEEDED: "Succeeded / inspect outputs",
}


def timestamp(value: float) -> str:
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except OSError, OverflowError, ValueError:
        return "unknown"


def row_progress(row: Row) -> str:
    values = dict(row.details)
    if "completed" not in values or "steps" not in values:
        return row.summary
    count = f"{values['completed']}/{values['steps']}"
    started = values.get("started_at")
    when = timestamp(started)[11:19] if isinstance(started, int | float) else "-"
    return f"{count} {when} {row.summary}"


def step_label(step: Step) -> str:
    upstream = " / upstream required" if "network" in step.access else ""
    return plain(f"{step.kind}: {step.target}{upstream}")


def progress_label(progress: Progress) -> str:
    count = ""
    if progress.completed is not None or progress.total is not None or progress.state == "running":
        completed = "?" if progress.completed is None else str(progress.completed)
        total = "?" if progress.total is None else str(progress.total)
        count = f" {completed} / {total}"
    return plain(f"{progress.state}{count} {progress.detail}").strip()


def launched(job: Job) -> InstanceKey | None:
    review = job.review
    if (
        review.operation != "instances.start"
        or job.state != JobState.SUCCEEDED
        or len(review.steps) != 1
        or review.steps[0].kind != "start"
        or len(job.progress) != 1
        or job.progress[0].state != "succeeded"
    ):
        return None
    receipt, facts = dict(job.progress[0].outputs), dict(review.facts)
    endpoint, daemon = receipt.get("endpoint"), receipt.get("daemon")
    container = receipt.get("container")
    if (
        not isinstance(endpoint, str)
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


def report_target(job: Job) -> Target | None:
    review = job.review
    if (
        review.operation != "benchmark"
        or not job.state.terminal
        or len(review.steps) != 1
        or review.steps[0].kind != "benchmark"
        or review.steps[0].target != review.target
        or len(job.progress) != 1
    ):
        return None
    progress = job.progress[0]
    receipt = dict(progress.outputs)
    key, proof = receipt.get("report"), receipt.get("proof")
    outcomes = {
        "succeeded": ("complete",),
        "failed": ("failed", "partial", "unsupported"),
        "cancelled": ("cancelled", "partial", "failed", "complete", "unsupported"),
    }
    if (
        not isinstance(key, str)
        or not re.fullmatch("report:[a-f0-9]{32}", key)
        or not isinstance(proof, str)
        or not re.fullmatch("[a-f0-9]{64}", proof)
        or progress.state != job.state.value
        or receipt.get("outcome") not in outcomes.get(progress.state, ())
    ):
        return None
    return Target(review.store, key, proof)


def receipt_text(receipt: Receipt) -> str:
    return "\n".join(
        (submission_identity(receipt.store, receipt.submission_id), plain(f"Job: {receipt.job_id}"))
    )


def job_text(
    job: Job, now: float, *, expanded: bool, guidance: str = "", receipt: Receipt | None = None
) -> str:
    review = job.review
    lines = [
        plain(f"{review.operation}: {review.target} / {job.state}"),
    ]
    if receipt:
        lines.append(receipt_text(receipt))
    if guidance:
        lines.append(guidance)
    if not receipt:
        lines.append(plain(f"Store: {review.store} / Job: {job.id}"))
    lines.append(f"Attempt: {job.attempt} / Revision: {job.revision}")
    if instance := launched(job):
        lines.extend(
            (
                plain(f"Launch: {instance.endpoint} / {instance.daemon}"),
                instance.container,
                "Start recorded / inspect the instance for current readiness.",
            )
        )
    if job.started_at is not None:
        end = job.ended_at if job.ended_at is not None else now
        lines.append(f"Started: {timestamp(job.started_at)} / Elapsed: {end - job.started_at:.0f}s")
    else:
        lines.append("Start time not recorded")
    if job.ended_at is not None:
        lines.append(f"Ended: {timestamp(job.ended_at)}")
    completed = sum(p.state == "succeeded" for p in job.progress)
    lines.append(f"Steps: {completed} / {len(review.steps)} succeeded")
    for index, step in enumerate(review.steps):
        progress = job.progress[index] if index < len(job.progress) else None
        status = progress_label(progress) if progress else "No evidence"
        lines.append(f"{index + 1}. {step_label(step)} / {status}")
        if expanded and progress:
            lines.extend(plain(f"  Output / {key}: {value}") for key, value in progress.outputs)
            lines.extend(plain(f"  Requires: {label}") for label in step.requires)
    if expanded:
        lines.extend(plain(f"Claim: {claim}") for claim in review.claims)
    return "\n".join(lines)
