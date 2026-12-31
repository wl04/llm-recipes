"""Present one saved profile and its current decision or observed outcome."""

from dataclasses import dataclass

from rich.text import Text

from llm_recipes.application.contracts import Job, JobState, Row
from llm_recipes.application.instances import START
from llm_recipes.application.profiles.inventory import preparation_revision
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain, runtime_family_label
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.reviews.launch import start_panels
from llm_recipes.tui.reviews.presentation import (
    build_panels,
    device_label,
    preparation_notices,
    preparation_panels,
    preparation_step,
)
from llm_recipes.tui.reviews.view import StartPreview
from llm_recipes.tui.workspaces.instances.evidence import inference_verification
from llm_recipes.tui.workspaces.jobs.launch import StartProgress
from llm_recipes.tui.workspaces.jobs.presentation import job_status, progress_label


@dataclass(frozen=True, slots=True)
class Pane:
    body: Text
    state: str
    message: str
    tone: str


type _Fields = list[tuple[str, str]]


def _body(row: Row, muted: str, fields: _Fields) -> Text:
    body = Text.assemble(("Profile   ", muted), (plain(f"{row.label}  ·  r{row.revision}"), "bold"))
    model, separator, runtime = row.summary.rpartition(" / ")
    family, space, version = runtime.partition(" ")
    summary = model + separator + runtime_family_label(family) + space + version
    device = next((value for label, value in fields if label == "GPU"), "")
    if not device and (claim := dict(row.details).get("device")):
        device = device_label(str(claim))
    identity = [("Resources", summary)]
    if device:
        identity.append(("Device", device))
    for label, value in [*identity, *fields]:
        if label == "GPU":
            continue
        body.append("\n")
        if label:
            body.append(f"{plain(label):<9} ", muted)
        body.append(plain(value))
    return body


def _prepare(preview: BuildPreview) -> _Fields:
    review = preview.review
    panels = preparation_panels(review)
    build = build_panels(preview)
    count = len(review.steps)
    steps = [
        effect.removeprefix(f"{index}   ") for index, effect in enumerate(panels.effects[:count], 1)
    ]
    fields: _Fields = [("Prepare", " → ".join(steps))] if steps else []
    fields.extend(("", effect) for effect in panels.effects[count:])
    disk = panels.disk
    if build.free:
        facts = dict(review.facts)
        if facts.get("additional_disk") == facts.get("peak_disk"):
            disk = build.disk
        disk += f" · {build.free}"
    gpu = panels.recheck.removeprefix("GPU: ")
    memory = panels.mode.partition(" · ")[0].removeprefix("GPU at start: ")
    fields.extend(
        (
            ("Disk peak", disk),
            ("Download", build.transfer if build.free else panels.transfer),
            ("Docker", ("Ready · " if panels.allowed else "") + panels.docker),
            ("GPU", f"{gpu} · {memory} at start"),
        )
    )
    fields.extend(("", note) for note in preparation_notices(review, []).splitlines())
    return fields


def _start(preview: StartPreview) -> _Fields:
    facts = dict(preview.review.facts)
    panels = start_panels(preview.review, preview.profile, projected=preview.projected)
    binding = f"127.0.0.1:{facts.get('port')} · Model ID {facts.get('served_id')}"
    fields = [("Proposed", binding)]
    # The anchored identity replaces the model and runtime rows, not the launch settings.
    for line in (*panels.effects[2:], *panels.target_rows[1:3]):
        label, _, value = line.partition(" ")
        if label == "Install":
            continue
        fields.append((label, value.lstrip()))
    if preview.projected:
        fields.append(("Memory", preview.projected))
    if preview.warning:
        fields.append(("Warning", preview.warning))
    fields.extend(("Warning", warning) for warning in preview.review.warnings)
    return fields


def _connection(row: Row, live: Row | None, progress: StartProgress | None) -> _Fields:
    if live and live.state == "Ready" and "connect" in live.actions:
        facts = dict(live.details)
        profile = facts.get("profile")
        url = live.summary
        inference = inference_verification(live)
    elif progress and progress.state == "Ready" and progress.launch:
        review = progress.job.review
        facts = dict(review.facts)
        profile = review.target
        url = progress.rows[0][0] if progress.rows else ""
        inference = dict(progress.rows).get("Inference verification", "Unknown")
    else:
        return []
    port, model = facts.get("port"), facts.get("served_id")
    if (
        profile != row.key
        or str(facts.get("profile_revision")) != row.revision
        or not isinstance(model, str)
        or not model
        or type(port) is not int
        or url != f"http://127.0.0.1:{port}/v1"
        or dict(row.details).get("service") != f"127.0.0.1:{port} / {model}"
    ):
        return []
    return [("Base URL", url), ("Model ID", model), ("Inference", inference)]


def _job(job: Job) -> _Fields:
    review = job.review
    launching = review.operation == START
    revision = (
        dict(review.facts).get("profile_revision") if launching else preparation_revision(review)
    )
    operation = "Start" if launching else "Prepare"
    fields = [(operation, f"Revision {revision or '?'} · {len(review.steps)} steps")]
    for step, current in zip(review.steps, job.progress, strict=False):
        label = "Start" if launching else preparation_step(step)
        status = progress_label(current).replace(" ? / ?", "").replace("unstarted", "Waiting")
        fields.append(("", f"{label} · {status}"))
    return fields


def _tone(state: str) -> str:
    if state in ("Queued", "Running", "Starting"):
        return "active"
    if state == "Succeeded":
        return "success"
    return "failed" if state == "Failed" else "warning"


def profile_pane(
    row: Row,
    muted: str,
    *,
    prepare: BuildPreview | None = None,
    start: StartPreview | None = None,
    job: Job | None = None,
    progress: StartProgress | None = None,
    live: Row | None = None,
    problem: Problem | None = None,
) -> Pane:
    """Keep the saved identity visible even when observation fails."""
    if problem:
        tone = "failed" if problem.reason == Reason.FAILED else "warning"
        state = "Needs a check" if problem.reason == Reason.UNCERTAIN else "Blocked"
        return Pane(_body(row, muted, [("Problem", problem.detail)]), state, explain(problem), tone)
    if connection := _connection(row, live, progress):
        return Pane(
            _body(row, muted, connection),
            "Ready",
            "Connect to the advertised model. Inference verification is separate.",
            "success",
        )
    if live:
        state = plain(live.state) if live.state != "Ready" else "Unconfirmed"
        starting = state == "Starting"
        hint = "Waiting for model advertisement." if starting else "Check Logs in Instances."
        return Pane(_body(row, muted, [("Service", state)]), state, hint, _tone(state))
    if preview := prepare or start:
        review = preview.review
        if isinstance(preview, BuildPreview):
            fields = _prepare(preview)
            state, message = "Needs preparation", "No service will start. Reuse verified files."
        else:
            fields = _start(preview)
            state, message = "Prepared", "Runs until stopped. No build, download or inference test."
        if review.blockers:
            return Pane(_body(row, muted, fields), "Blocked", plain(review.blockers[0]), "warning")
        tone = "warning" if review.warnings or (start and start.warning) else "normal"
        if job and job.state == JobState.FAILED:
            failed = next((step.detail for step in job.progress if step.state == "failed"), "")
            message = plain(f"Previous attempt failed: {failed or 'Check the remaining work.'}")
            tone = "warning"
        return Pane(_body(row, muted, fields), state, message, tone)
    if progress:
        fields = [("Start", progress.target)]
        if progress.state == "Ready":
            return Pane(
                _body(row, muted, fields), "Unconfirmed", "Check the current instance.", "warning"
            )
        fields.append(("", progress.stage))
        fields.extend((name, value) if value else ("", name) for name, value in progress.rows)
        state = plain(progress.state)
        hint = {
            "Queued": "Switching tabs does not cancel the job.",
            "Starting": "Switching tabs does not stop the service.",
        }.get(state, progress.hint)
        return Pane(_body(row, muted, fields), state, plain(hint), _tone(state))
    if job:
        state, _, message = job_status(job).partition(" / ")
        if job.state == JobState.SUCCEEDED and job.review.operation == START:
            message = "Start recorded. Check the instance for readiness."
        return Pane(_body(row, muted, _job(job)), state, message, _tone(state))
    return Pane(_body(row, muted, []), "Checking", "Checking profile readiness…", "normal")
