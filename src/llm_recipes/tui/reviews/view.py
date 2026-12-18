"""Review one intent, admit it explicitly and recover an unanswered submission."""

import asyncio
from collections.abc import Callable

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Job, Receipt
from llm_recipes.application.jobs.recovery import (
    Attempt,
    Intent,
    Recovery,
    RecoveryResult,
    RecoveryState,
)
from llm_recipes.domain.contracts import Options, Problem, Reason, Review
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.presentation import details, difference, summary
from llm_recipes.tui.reviews.submission import REFUSALS, StaleSubmission, Submission, acknowledge
from llm_recipes.tui.workspaces.jobs.commands import JobCommands

INTENTS = {
    "prepare": ("prepare", "Review preparation"),
    "runtimes.build": ("build", "Review build only"),
    "runtimes.install": ("register_bundle", "Register trusted runtime bundle"),
    "models.acquire": ("download", "Download pinned files"),
    "instances.start": ("start", "Review instance start"),
    "instances.verify": ("verify", "Review functional verification"),
    "benchmark": ("benchmark", "Review benchmark"),
    "benchmark.install": ("install_tool", "Review optional tool installation"),
    "cleanup": ("cleanup", "Review irreversible removal"),
    "instances.stop": ("stop", "Review instance stop"),
    "clients.pi": ("pi", "Review Pi configuration"),
    "endpoints.release": ("release", "Review endpoint release"),
    "endpoints.rebind": ("rebind", "Review endpoint replacement"),
    "endpoints.reconcile": ("reconcile", "Review endpoint reconciliation"),
}


class ReviewScreen(Inspection[Review]):
    BINDINGS = bindings("review")
    AUTO_FOCUS = "#review-back"

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        target: Target,
        offline: bool,
        preview: Callable[[], Review],
        *,
        retry: Job | None = None,
        operation: str = "prepare",
        subject: str = "",
        pinned: Options = (),
        guard: Callable[[Review], None] | None = None,
        purpose: str = "",
    ) -> None:
        super().__init__("review", reads, offline, preview, self.show_review)
        self.commands = commands
        self.retry = retry
        if operation not in INTENTS:
            raise Problem(Reason.INVALID, "Unsupported review intent")
        self.action, self.heading = (
            ("retry", "Review failed steps") if retry else INTENTS[operation]
        )
        if purpose:
            if operation != "prepare" or retry or purpose not in ("verify_image", "build_verify"):
                raise Problem(Reason.INVALID, "Unexpected preparation purpose")
            self.action = purpose
            self.heading = "Review " + purpose.replace("_", " ")
        self.guard = guard
        self.subject = subject
        self.pinned = pinned
        self.intent: Intent = (target.store, "retry" if retry else operation, target.key)
        self.scope = (
            target.store,
            retry.review.operation if retry else operation,
            retry.review.target if retry else target.key,
        )
        self.submission = commands.unanswered.get(self.intent)
        self.receipt: Receipt | None = None
        self.saved_attempt: Attempt | None = None
        self.absent_attempt: Attempt | None = None
        self.changes = ""
        self.changes_seen = False
        self.body = Static(id="review-summary")
        self.evidence = Static(id="review-details")
        self.evidence.display = False
        self.viewport = VerticalScroll(self.body, self.evidence)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.heading, classes="title")
            yield self.viewport
            yield self.bar

    def restore(self, result: Result | None) -> None:
        if result is None and "expand" in self.context.actions:
            # Keep the displayed review intact. Admission still rechecks it before any effect.
            return
        super().restore(result)

    def reload(self, *, manual: bool = False) -> None:
        if not self.active or self.receipt:
            return
        if self.intent in self.commands.unanswered:
            self.show_unknown()
            return
        self.evidence.display = False
        self.present("Resolving current plan…", "No work submitted")
        if (recovery := self.commands.recovery) is None:
            super().reload(manual=manual)
            return
        if manual and (saved := self.saved_attempt or self.absent_attempt):
            self.check_saved(recovery, saved)
            return
        absent = self.absent_attempt

        def resolve() -> Attempt | Review:
            saved = recovery.find(self.intent)
            return saved if saved and saved != absent else self.query_result()

        self.reads.start(resolve, self.receive_review, manual=manual)

    def receive_review(self, result: Attempt | Review | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Attempt):
            self.saved_attempt = result
            self.show_saved()
        else:
            self.saved_attempt = None
            super().receive(result)

    def check_saved(self, recovery: Recovery, saved: Attempt) -> None:
        self.saved_attempt = saved
        self.present("Reading the original submission.", "Checking submission…")
        self.reads.start(lambda: recovery.check(saved), self.show_saved)

    def show_saved(self, result: RecoveryResult | Problem | None = None) -> None:
        saved = self.saved_attempt
        if not self.active or not saved:
            return
        if isinstance(result, RecoveryResult):
            if result.state == RecoveryState.STALE:
                self.saved_attempt = self.absent_attempt = self.submission = None
                self.reload()
                return
            if result.state == RecoveryState.ABSENT:
                self.absent_attempt = saved
                self.saved_attempt = None
                self.reload()
                return
            if result.receipt:
                self.show_receipt(result.job.review if result.job else None, result.receipt)
                return
        status = result.state if isinstance(result, RecoveryResult) else "Submission unanswered"
        detail = explain(result) if isinstance(result, Problem) else "Check before approving again."
        self.present(f"{plain(saved.operation)}\n{detail}", status, "warning", actions=("check",))

    def show_review(self, review: Review) -> None:
        if self.guard:
            try:
                self.guard(review)
            except Problem as error:
                self.evidence.display = False
                self.present(explain(error), "Approval unavailable / refresh selection", "failed")
                return
        facts = dict(review.facts)
        if (review.store, review.operation, review.target) != self.scope or any(
            key in facts and facts[key] != value for key, value in self.pinned
        ):
            self.present(
                "Review scope changed. Return to the source and refresh.",
                "Approval unavailable",
                "failed",
            )
            return
        if receipt := self.commands.cleared.get((review.store, review.digest)):
            self.show_receipt(review, receipt)
            return
        if self.absent_attempt and self.absent_attempt.digest != review.digest:
            self.present(
                "The original attempt was not admitted. The review changed. "
                "Dismiss the absent attempt in Jobs, then refresh this review.",
                "Review changed",
                "warning",
            )
            return
        previous = self.submission
        if previous is None or previous.review.digest != review.digest:
            self.changes = difference(previous.review, review) if previous else ""
            self.changes_seen = False
            absent = self.absent_attempt
            self.submission = (
                Submission(review, id=absent.submission_id, durable=absent)
                if absent
                else Submission(review)
            )
        else:
            previous.review = review
        self.evidence.update(Text(details(review)))
        self.evidence.display = False
        self.viewport.scroll_to(y=0, animate=False)
        text = summary(review, self.retry is not None)
        if self.subject:
            text = "\n".join(
                (
                    self.subject,
                    *(
                        plain(f"{key.title()}: {facts[key]}")
                        for key in ("changes", "port", "service", "replacement")
                        if key in facts
                    ),
                    text,
                )
            )
        if self.changes and not self.changes_seen:
            self.present(
                text,
                "Review changed / view changes before deciding",
                "warning",
                actions=("expand", "changes"),
            )
            return
        if self.changes:
            text = f"{self.changes}\n\n{text}"
        try:
            review.require(self.scope[0], review.digest)
            if self.offline and any("network" in step.access for step in review.steps):
                raise Problem(Reason.BLOCKED, "Offline: upstream access required")
        except Problem as error:
            self.present(text, plain(error.detail), "warning", actions=("expand",))
            return
        self.present(
            text,
            "Review changed / decide again" if self.changes else "No work submitted",
            "warning" if self.changes else "normal",
            actions=(self.action, "expand"),
        )

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.context != "review state":
            if item.command == "back" and self.receipt:
                self.finish_receipt()
            super().dispatch(item)
            return
        if self.bar.layout_result.blocked:
            return
        if item.command == "check" and self.saved_attempt and (recovery := self.commands.recovery):
            self.check_saved(recovery, self.saved_attempt)
            return
        if item.destination == "job" and self.receipt and self.receipt.detail_id:
            self.finish_receipt()
            self.dismiss(Result(item, self.receipt.detail_id, self.receipt))
            return
        attempt = self.submission
        if not attempt:
            return
        if item.command == "expand":
            self.evidence.display = not self.evidence.display
            self.set_focus(self.viewport)
            self.viewport.scroll_to(y=0, animate=False)
        elif item.command == "changes":
            self.set_focus(self.viewport)
            self.changes_seen = True
            self.show_review(attempt.review)
        elif item.command == self.action:
            self.approve(attempt)
        elif item.command == "check" and not attempt.sending:
            if self.commands.unanswered.get(self.intent) is not attempt:
                self.submission = None
                self.reload()
                return
            self.present(f"Submission: {attempt.id}", "Checking submission…")
            self.reads.start(
                lambda: self.commands.check_submission(attempt),
                lambda result: self.checked(attempt, result),
            )

    def finish_receipt(self) -> None:
        attempt = self.saved_attempt or (self.submission.durable if self.submission else None)
        acknowledge(self.app, self.commands.recovery, attempt)

    def approve(self, attempt: Submission) -> None:
        if self.intent in self.commands.unanswered or self.receipt:
            return
        self.reads.stop()
        self.commands.unanswered[self.intent] = attempt
        attempt.sending = True
        self.set_focus(self.viewport)
        self.show_unknown()
        self.app.run_worker(self.submit(attempt), group="admissions")

    async def submit(self, attempt: Submission) -> None:
        try:
            result: Review | Receipt | Problem = await asyncio.to_thread(
                self.commands.submit, self.intent, attempt
            )
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        if not self.is_mounted or not self.active:
            if (
                self.commands.recovery
                and attempt.durable is None
                and self.commands.unanswered.get(self.intent) is attempt
            ):
                del self.commands.unanswered[self.intent]
            return
        if self.commands.unanswered.get(self.intent) is not attempt:
            self.reload()
            return
        if isinstance(result, Review):
            self.absent_attempt = None
            del self.commands.unanswered[self.intent]
            self.show_review(result)
        elif isinstance(result, Problem) and result.reason in REFUSALS:
            self.absent_attempt = self.submission = None
            del self.commands.unanswered[self.intent]
            self.present(explain(result), "Not admitted / refresh to review", "failed")
        else:
            self.checked(attempt, result)

    def show_unknown(self, error: str = "") -> None:
        attempt = self.commands.unanswered[self.intent]
        self.evidence.display = False
        self.viewport.scroll_to(y=0, animate=False)
        self.present(
            plain(f"{attempt.review.operation}: {attempt.review.target}")
            + f"\nSubmission: {attempt.id}\nWork may be active. Check before retrying.\n{error}",
            "Submitting…" if attempt.sending else "Submission unknown",
            "warning",
            actions=("check",),
        )

    def checked(self, attempt: Submission, result: Receipt | Problem | None) -> None:
        if not self.active:
            return
        if self.commands.unanswered.get(self.intent) is not attempt:
            if self.submission is attempt:
                self.submission = None
            self.reload()
            return
        if isinstance(result, StaleSubmission):
            del self.commands.unanswered[self.intent]
            self.submission = self.absent_attempt = None
            self.reload()
        elif isinstance(result, Problem):
            self.show_unknown(explain(result))
        elif result is None:
            del self.commands.unanswered[self.intent]
            self.absent_attempt = attempt.durable
            self.reload()
        elif not attempt.matches(result):
            self.show_unknown("Receipt identity changed")
        else:
            del self.commands.unanswered[self.intent]
            if result.history_cleared:
                self.commands.cleared[result.store, result.digest] = result
            self.show_receipt(attempt.review, result)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        self.receipt = receipt
        self.present(
            plain(f"{review.operation}: {review.target}" if review else "Original submission")
            + f"\nSubmission: {receipt.submission_id}\n"
            + plain(f"Job: {receipt.job_id} / {receipt.disposition}")
            + "\n"
            + plain(f"Store: {receipt.store}"),
            "History cleared / previously admitted" if receipt.history_cleared else "Admitted",
            "success",
            actions=("job",) if receipt.detail_id else (),
        )
