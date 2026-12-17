"""Review local model imports and follow their durable Jobs."""

import sys
from dataclasses import asdict
from shlex import quote
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import uuid4

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.application.models.importing import REGISTER, TRANSFER, import_request
from llm_recipes.cli.presentation import terminal_line
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical

if TYPE_CHECKING:
    from argparse import Namespace

    from llm_recipes.application.contracts import Job, Operations, Receipt
    from llm_recipes.bootstrap import Launcher


_POLL_SECONDS = 0.25
_PROGRESS_SECONDS = 1.0
_QUEUE_SECONDS = 10.0
_EFFECTS = {
    "move": "Move files into managed storage and remove the original directory entries.",
    "copy": "Copy files into managed storage and keep the originals.",
    "symlink": "Create symbolic links. Keep the original files at their current paths.",
    "hard-link": "Create hard links. The original and managed paths share the same file.",
}


def _notice(message: str, *, end: str = "\n") -> None:
    print(terminal_line(message), end=end, file=sys.stderr, flush=True)


def _show_review(review: Review) -> None:
    facts = dict(review.facts)
    mode = facts.get("mode")
    if isinstance(mode, str) and mode in _EFFECTS:
        _notice(_EFFECTS[mode])
    if destination := facts.get("destination"):
        _notice(f"Destination: {canonical(destination)}")
    if (size := facts.get("bytes_to_copy")) is not None:
        _notice(f"Copy: {size} bytes")
    if variants := facts.get("variants"):
        _notice(f"Variants (--variant FINGERPRINT): {variants}")
    for step in review.steps:
        inputs = dict(step.inputs)
        if step.kind == TRANSFER:
            _notice(f"  {canonical(inputs['source'])} -> {canonical(step.target)}")
            if blob := inputs.get("blob"):
                _notice(f"    Pinned cache blob: {canonical(blob)}")
        elif step.kind == REGISTER:
            _notice(f"  Register {canonical(inputs.get('name'))} from {canonical(step.target)}")
    for warning in review.warnings:
        _notice(f"Warning: {warning}")
    for blocker in review.blockers:
        _notice(f"Blocked: {blocker}")
    _notice(f"Approval digest: {review.digest}")


def _confirmed(review: Review) -> bool:
    _show_review(review)
    if review.blockers or not review.steps:
        return False
    _notice("Import these files? [y/N] ", end="")
    try:
        return sys.stdin.readline().strip().lower() in {"y", "yes"}
    except KeyboardInterrupt:
        _notice("")
        _notice("Import not approved")
        return False


def _progress(job: Job) -> str:
    shards = done = total = completed = 0
    active = ""
    for step, progress in zip(job.review.steps, job.progress, strict=True):
        if step.kind != TRANSFER:
            continue
        size = progress.total if progress.total is not None else (step.size or 0)
        copied = progress.completed
        if copied is None:
            copied = size if progress.state == "succeeded" else 0
        shards += 1
        done += progress.state == "succeeded"
        total += size
        completed += copied
        if progress.state == "running":
            name = canonical(step.target)
            active = f" | {name}: {copied}/{size} bytes" if size else f" | {name}"
    return (
        f"{job.id}: {job.state} | {done}/{shards} files | {completed}/{total} bytes copied{active}"
    )


def _follow(ops: Operations, job_id: str) -> JobState:
    remedy = f"Inspect with `llm-recipes jobs show {job_id}`"
    started = monotonic()
    last_report = started - _PROGRESS_SECONDS
    last_message = ""
    try:
        _notice(f"Import Job: {job_id}")
        while True:
            try:
                job = ops.inspect_job(job_id)
            except Problem as exc:
                raise Problem(exc.reason, f"Job {job_id}: {exc.detail}", job_id, remedy) from exc
            now = monotonic()
            stopped = job.state.terminal or job.state in (JobState.BLOCKED, JobState.UNCERTAIN)
            if stopped or now - last_report >= _PROGRESS_SECONDS:
                message = _progress(job)
                if message != last_message:
                    _notice(message)
                    last_report, last_message = now, message
            if job.state == JobState.SUCCEEDED:
                return job.state
            if stopped:
                reason = {
                    JobState.BLOCKED: Reason.BLOCKED,
                    JobState.UNCERTAIN: Reason.UNCERTAIN,
                }.get(job.state, Reason.FAILED)
                detail = next((p.detail for p in job.progress if p.detail), "")
                message = f"Job {job_id}: {job.state}"
                if detail:
                    message += f" ({detail})"
                raise Problem(reason, message, job_id, remedy)
            if job.state == JobState.QUEUED and now - started >= _QUEUE_SECONDS:
                if "resume_queued" in job.actions:
                    remedy += f"; resume the same Job with `llm-recipes jobs resume {job_id}`"
                raise Problem(Reason.UNAVAILABLE, f"Job {job_id} is still queued", job_id, remedy)
            sleep(_POLL_SECONDS)
    except KeyboardInterrupt as exc:
        raise Problem(
            Reason.UNCERTAIN, f"Stopped monitoring Job {job_id}; not cancelled", job_id, remedy
        ) from exc


def _receipt_result(ops: Operations, receipt: Receipt) -> dict[str, object]:
    result = {**asdict(receipt), "state": receipt.state}
    if (job_id := receipt.detail_id) is not None:
        result["disposition"] = _follow(ops, job_id)
    return result


def run(app: Launcher, options: Namespace) -> dict[str, object]:
    digest: str | None = options.approve
    submission_id: str | None = options.submission_id
    if (digest is None) != (submission_id is None):
        raise Problem(Reason.INVALID, "Supply both approval digest and submission ID")
    ops = app.operations()
    if submission_id is not None and (receipt := ops.inspect_submission(submission_id)):
        if receipt.digest != digest:
            raise Problem(Reason.CONFLICT, "Submission key already used")
        return {**asdict(receipt), "state": receipt.state}

    request = import_request(
        tuple(options.paths),
        options.mode,
        selected=options.variant,
        name=options.display_name,
        offline=options.offline,
    )
    review = ops.preview(request, app.observe(Workspace.MODELS))
    preview = {**asdict(review), "digest": review.digest}
    if options.dry_run:
        return preview
    if submission_id is None:
        if not (sys.stdin.isatty() and sys.stderr.isatty()):
            _notice("Preview only. To import, repeat with --approve DIGEST --submission-id ID.")
            return preview
        if not _confirmed(review):
            return preview
        digest, submission_id = review.digest, str(uuid4())

    assert digest is not None
    review.require(review.store, digest)
    key = quote(submission_id) if submission_id.isprintable() else canonical(submission_id)
    _notice(f"Submission ID: {key} (approval digest: {digest})")
    try:
        result = ops.approve(review, submission_id)
    except KeyboardInterrupt as exc:
        raise Problem(
            Reason.UNCERTAIN,
            "Admission interrupted; outcome unknown",
            submission_id,
            f"Check `llm-recipes jobs submission {key}`. Reuse this submission ID if absent",
        ) from exc
    if isinstance(result, Review):
        raise Problem(Reason.CHANGED, "Inputs changed", remedy="Review again")
    return _receipt_result(ops, result)
