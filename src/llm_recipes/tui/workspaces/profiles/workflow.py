"""Bind the working pane and its commands to one selected profile revision."""

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from rich.text import Text

from llm_recipes.application.contracts import Job, JobState, Receipt, Row, Snapshot, Workspace
from llm_recipes.application.instances import START
from llm_recipes.application.jobs import can_run_docker_job_here
from llm_recipes.application.jobs.recovery import Attempt, Intent, RecoveryState
from llm_recipes.application.profiles import DeviceChanged
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.frame import WorkspaceFrame
from llm_recipes.tui.components.inventory import InventoryTable, Target, plain
from llm_recipes.tui.connections.view import Connect
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action, Context
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.reviews.presentation import details, difference
from llm_recipes.tui.reviews.submission import REFUSALS, StaleSubmission, Submission, acknowledge
from llm_recipes.tui.workspaces.instances.identity import Launch, identity
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, eligible
from llm_recipes.tui.workspaces.jobs.detail import JobDetail, job_decision
from llm_recipes.tui.workspaces.profiles.decision import Decision, inspect_profile
from llm_recipes.tui.workspaces.profiles.launch import ProfileDetails
from llm_recipes.tui.workspaces.profiles.pane import profile_pane
from llm_recipes.tui.workspaces.resources import Resources

if TYPE_CHECKING:
    from llm_recipes.tui.app import LauncherApp


@dataclass(frozen=True, slots=True)
class InspectionResult:
    decision: Decision
    saved: Attempt | None = None
    absent: Attempt | None = None


def _cleared(receipt: Receipt) -> Problem:
    return Problem(
        Reason.BLOCKED,
        f"History cleared. Job {receipt.job_id} / {receipt.disposition}.",
        remedy="Check Jobs.",
    )


def _inspect(
    commands: JobCommands, resources: Resources, snapshot: Snapshot, row: Row
) -> InspectionResult:
    recovery = commands.recovery
    absent = None
    if recovery:
        for operation in (START, "prepare"):
            saved = recovery.find((snapshot.store, operation, row.key))
            if not saved:
                continue
            result = recovery.check(saved)
            if result.state == RecoveryState.ABSENT:
                absent = saved
            elif not result.receipt:
                return InspectionResult(Decision(), saved=saved)
            elif result.receipt.history_cleared:
                raise _cleared(result.receipt)
    decision = inspect_profile(commands, resources.runtimes, snapshot, row)
    return InspectionResult(decision, absent=absent)


def _review(decision: Decision) -> Review | None:
    preview = decision.prepare or decision.start
    return preview.review if preview else None


class ProfileFlow:
    def __init__(self, app: LauncherApp, resources: Resources) -> None:
        self.app = app
        self.resources = resources
        self.commands = resources.commands
        self.reads = resources.reads
        self.snapshot: Snapshot | None = None
        self.target: Target | None = None
        self.decision = Decision()
        self.saved: Attempt | None = None
        self.attempt: Submission | None = None
        self.painted: Submission | None = None
        self.clipped = False
        self.busy = False
        self.notice = ""
        self.changed = ""

    def current(self) -> bool:
        return (
            self.app.context.owner == "shell"
            and self.target is not None
            and self.app.table.target == self.target
            and self.app.table.snapshot is self.snapshot
        )

    @property
    def polling(self) -> bool:
        job, progress = self.decision.job, self.decision.progress
        return bool(
            (job and job.state in (JobState.QUEUED, JobState.RUNNING, JobState.CANCELLING))
            or (progress and (progress.poll or progress.state == "Ready"))
            or (self.decision.live and self.decision.live.state in ("Ready", "Starting"))
        )

    def unanswered(self) -> Submission | None:
        if target := self.target:
            for operation in (START, "prepare"):
                if attempt := self.commands.unanswered.get((target.store, operation, target.key)):
                    return attempt
        return None

    def select(self, table: InventoryTable) -> None:
        snapshot, row, target = table.snapshot, table.selected, table.target
        if (
            table.scope != Workspace.PROFILES
            or table.loading
            or not snapshot
            or not row
            or not target
            or not self.resources.matches_store(snapshot.store)
        ):
            self.snapshot = None
            self.painted = None
            return
        if snapshot is self.snapshot and target == self.target:
            return
        if self.app.context.owner != "shell":
            return
        previous = self.attempt if target == self.target else None
        if target != self.target:
            self.notice = self.changed = ""
        self.target, self.snapshot = target, snapshot
        self.attempt = self.painted = None
        self.saved = None
        self.decision = Decision()
        self.clipped = self.busy = False
        self.app.bar.cancel_pointer_presses()
        self.reads.stop()
        if self.unanswered():
            return

        def apply(result: InspectionResult | Problem) -> None:
            if not self.current() or self.target != target or self.snapshot is not snapshot:
                return
            if isinstance(result, Problem):
                result = InspectionResult(Decision(problem=result))
            self.decision, self.saved = result.decision, result.saved
            if review := _review(self.decision):
                self.offer(review, result.absent, previous, snapshot.offline)
            self.app.present()
            self.reads.schedule(self.polling)

        self.reads.start(lambda: _inspect(self.commands, self.resources, snapshot, row), apply)

    def offer(
        self, review: Review, absent: Attempt | None, previous: Submission | None, offline: bool
    ) -> None:
        try:
            if cleared := self.commands.cleared.get((review.store, review.digest)):
                raise _cleared(cleared)
            review.require(review.store, review.digest)
            if offline and any("network" in step.access for step in review.steps):
                raise Problem(Reason.BLOCKED, "Offline: network access required")
            if absent and absent.digest != review.digest:
                raise Problem(
                    Reason.CHANGED, "The plan changed. Dismiss the absent attempt in Jobs."
                )
        except Problem as error:
            self.decision = replace(self.decision, problem=error)
            return
        if (
            previous
            and previous.review.operation == review.operation
            and previous.review.digest != review.digest
        ):
            self.changed = difference(previous.review, review)
        self.attempt = (
            Submission(review, id=absent.submission_id, durable=absent)
            if absent
            else Submission(review)
        )

    def next_action(self) -> tuple[str, str]:
        decision = self.decision
        progress, job = decision.progress, decision.job
        if self.busy:
            return "", ""
        if unanswered := self.unanswered():
            return ("", "") if unanswered.sending else ("profile_check", "Check submission")
        if self.saved:
            return "profile_check", "Check submission"
        if self.problem_access() and self.reads.authenticate:
            return "profile_access", "Check Docker access"
        if decision.problem:
            if isinstance(decision.problem, DeviceChanged) or decision.problem.reason in (
                Reason.INVALID,
                Reason.MISSING,
                Reason.BLOCKED,
                Reason.UNSUPPORTED,
            ):
                return "edit", "Edit profile"
            return "refresh", "Refresh"
        if job and self.snapshot and self.commands.can_check_outcome(job, self.snapshot.offline):
            return "profile_outcome", "Check outcome"
        if progress or decision.live:
            if (progress and progress.state == "Ready" and progress.launch) or (
                decision.live
                and decision.live.state == "Ready"
                and "connect" in decision.live.actions
            ):
                return "profile_connect", "Connect"
            if (decision.live and decision.live.state != "Starting") or (
                progress and not progress.poll and job and job.state == JobState.SUCCEEDED
            ):
                return "refresh", "Refresh"
            return "", ""
        if self.changed:
            return "profile_changes", "Review changes"
        if self.attempt and not self.clipped:
            action = "start" if decision.start else "prepare"
            name = plain(self.app.table.selected.label) if self.app.table.selected else ""
            return action, f"{action.title()} {name}" if Text(
                name
            ).cell_len <= 22 else f"{action.title()} profile"
        return "", ""

    def problem_access(self) -> bool:
        problem, progress = self.decision.problem, self.decision.progress
        return bool(
            (problem and problem.reason == Reason.INTERACTIVE)
            or (progress and progress.interactive)
        )

    def context(self, base: Context, table: InventoryTable) -> Context:
        actions = tuple(a for a in base.actions if not a.startswith("profile_"))
        if table.scope != Workspace.PROFILES or not table.selected:
            return replace(base, actions=actions)
        actions = tuple(a for a in actions if a not in ("start", "preparation"))
        if table.loading:
            return replace(base, actions=actions, profile_action="", prepare=False)
        actions += ("profile_details",)
        action, label = "", ""
        if self.snapshot is table.snapshot and self.target == table.target:
            action, label = self.next_action()
            job = self.decision.job
            if job:
                actions += ("preparation",)
                if self.snapshot and "cancel" in eligible(job, self.snapshot.offline):
                    actions += ("profile_cancel",)
        if action and action not in actions:
            actions += (action,)
        return replace(
            base,
            actions=actions,
            profile_action=f"shell.{action}" if action else "",
            profile_label=label,
            prepare=action == "prepare",
        )

    def render(self, frame: WorkspaceFrame, row: Row, muted: str) -> tuple[Text, str, str]:
        d = self.decision
        pane = profile_pane(
            row,
            muted,
            prepare=d.prepare,
            start=d.start,
            job=d.job,
            progress=d.progress,
            live=d.live,
            problem=d.problem,
        )
        state, message, tone, body = pane.state, pane.message, pane.tone, pane.body
        attempt = self.unanswered()
        if self.saved or attempt:
            sending = attempt and attempt.sending
            state = "Submitting…" if sending else "Submission unknown"
            message = (
                "Waiting for confirmation."
                if sending
                else "Check the original request before trying again."
            )
            tone = "active" if sending else "warning"
            body = Text(plain(row.summary))
        if self.changed:
            message, tone = "The plan changed. Review the changes before deciding.", "warning"
        if self.notice:
            message = self.notice
        if self.clipped:
            message, tone = "Enlarge the terminal to see the full decision.", "warning"
        frame.show_selection(state)
        frame.table.update_cell(row.key, "State", Text(plain(state), justify="right", no_wrap=True))
        if self.snapshot and self.snapshot.offline:
            message = "Offline / " + message
        return body, message, tone

    def visible(self) -> bool:
        frame = self.app.frames[Workspace.PROFILES]
        region = frame.summary.content_region
        return bool(
            self.current()
            and self.app.screen.size == self.app.size
            and region.contains_region(frame.selection_title.region)
            and region.contains_region(frame.body.region)
            and frame.body.visible
            and frame.body.region.height
            and not self.app.bar.layout_result.blocked
        )

    def measure(self, attempt: Submission) -> None:
        if not self.current() or self.attempt is not attempt:
            return
        visible = self.visible()
        if visible == self.clipped:
            self.clipped = not visible
            self.app.present()
        else:
            self.painted = attempt if visible else None

    def refresh(self, target: Target, message: str = "") -> None:
        if self.current() and self.target == target:
            self.notice = message
            self.app.refresh_inventory()

    def dispatch(self, item: Action) -> None:
        snapshot, target, row = self.snapshot, self.target, self.app.table.selected
        if not self.current() or not snapshot or not target or not row or self.busy:
            return
        job, action = self.decision.job, item.id.removeprefix("shell.")
        if action == "profile_details" or action == "profile_changes":
            review = _review(self.decision)
            screen = ProfileDetails(self.reads, self.commands, snapshot, row)
            screen.evidence_text = (self.changed + "\n" if self.changed else "") + (
                details(review) if review else ""
            )
            self.reads.stop()
            if action == "profile_changes":
                self.changed = ""
            self.app.push_screen(screen, lambda _: self.refresh(target))
        elif action == "preparation" and job:
            self.reads.stop()
            self.app.push_screen(
                JobDetail(
                    self.reads,
                    self.commands,
                    Target(target.store, job.id, ""),
                    snapshot.offline,
                    expected_digest=job.review.digest,
                ),
                lambda _: self.refresh(target),
            )
        elif action == "profile_cancel" and job:
            self.reads.stop()

            def confirm(result: Result | None) -> None:
                if (
                    result
                    and result.action.id == "cancel.confirm"
                    and self.current()
                    and self.target == target
                ):
                    self.request_job_command(job, target, "cancel", snapshot.offline)
                else:
                    self.refresh(target)

            local = self.commands.running_here == (target.store, job.id)
            self.app.push_screen(job_decision(item, job, local=local), confirm)
        elif action == "profile_outcome" and job:
            self.request_job_command(job, target, "reconcile", snapshot.offline)
        elif action == "profile_connect":
            self.connect(target, snapshot.offline)
        elif action == "profile_access":
            self.reads.stop()
            if failure := self.reads.challenge():
                self.notice = failure
                self.app.present()
            else:
                self.refresh(target)
        elif action == "profile_check":
            if pending := self.unanswered():
                self.check(pending, target)
            else:
                self.refresh(target)
        elif action in ("prepare", "start"):
            attempt = self.attempt
            if (
                not attempt
                or attempt is not self.painted
                or not self.visible()
                or self.unanswered()
            ):
                return
            review = attempt.review
            intent = (target.store, review.operation, target.key)
            self.commands.unanswered[intent] = attempt
            attempt.sending = True
            self.app.set_focus(self.app.table, scroll_visible=False)
            self.attempt = self.painted = None
            self.reads.stop()
            self.app.present()
            self.app.run_worker(
                self.submit(intent, attempt, target, snapshot.offline), group="admissions"
            )

    def connect(self, target: Target, offline: bool) -> None:
        if not self.commands.launches:
            return
        observations, instances = self.commands.launches
        progress, live = self.decision.progress, self.decision.live
        launch = progress.launch if progress else None
        if live and (key := identity(live)):
            launch = Launch(target.store, key)
        if not launch:
            return
        if live:
            expected = dict(live.details)
        elif progress:
            expected = dict(progress.job.review.facts)
        else:
            return

        def show(result: tuple[Snapshot, Row] | Problem) -> None:
            if not self.current() or self.target != target or not launch:
                return
            if isinstance(result, Problem):
                self.refresh(target, explain(result))
                return
            row = result[1]
            facts = dict(row.details)
            if (
                row.state != "Ready"
                or facts.get("profile") != target.key
                or str(facts.get("profile_revision")) != target.revision
                or row.summary != f"http://127.0.0.1:{expected.get('port')}/v1"
                or any(
                    facts.get(key) != expected.get(key)
                    for key in ("profile_revision", "port", "served_id", "service", "image")
                )
            ):
                self.refresh(target, "Service changed. Check the current launch.")
                return
            self.app.push_screen(
                Connect(self.reads, observations, instances, self.commands, launch, row, offline),
                lambda _: self.refresh(target),
            )

        self.reads.start(lambda: launch.inspect(observations, "connect"), show)

    def request_job_command(self, job: Job, target: Target, command: str, offline: bool) -> None:
        key = target.store, job.id
        if key in self.commands.pending or command not in eligible(job, offline):
            return
        self.commands.pending.add(key)
        self.reads.stop()
        self.busy = True
        self.notice = (
            "Checking the original Start…" if command == "reconcile" else "Requesting cancellation…"
        )
        self.app.present()

        async def run() -> None:
            message = ""
            try:
                result = await asyncio.to_thread(
                    self.commands.execute, command, Target(*key, ""), job, offline
                )
                if result.state == JobState.UNCERTAIN:
                    message = "Outcome still unknown. The port stays reserved."
            except Problem as error:
                message = explain(error)
            finally:
                self.commands.pending.discard(key)
            self.refresh(target, message)

        self.app.run_worker(run(), group="job-commands")

    def check(self, attempt: Submission, target: Target) -> None:
        intent = target.store, attempt.review.operation, target.key

        def apply(result: Receipt | Problem | None) -> None:
            if self.commands.unanswered.get(intent) is not attempt:
                return
            if isinstance(result, StaleSubmission):
                del self.commands.unanswered[intent]
                self.refresh(target)
            elif result is None:
                del self.commands.unanswered[intent]
                self.refresh(target, "Request not admitted. Review before submitting again.")
            else:
                notice = ""
                if isinstance(result, Receipt):
                    notice = (
                        f"Job {result.job_id} / {result.disposition}. Resume in Jobs if queued."
                    )
                self.finish(intent, attempt, target, result, notice=notice)

        self.reads.start(lambda: self.commands.check_submission(attempt), apply)

    async def submit(
        self, intent: Intent, attempt: Submission, target: Target, offline: bool
    ) -> None:
        session = self.commands.requires_session(attempt.review)
        job = None
        notice = ""
        result: Receipt | Review | Problem
        try:
            if session and self.commands.session_job:
                raise Problem(Reason.BLOCKED, "Another job is using this terminal")
            result = await asyncio.to_thread(
                self.commands.submit, intent, attempt, session_build=True
            )
            if (
                session
                and isinstance(result, Receipt)
                and not result.history_cleared
                and attempt.matches(result)
            ):
                try:
                    observed = await asyncio.to_thread(self.commands.receipt_job, result)
                except Problem as error:
                    notice = f"Job {result.job_id} admitted. {explain(error)}"
                else:
                    if isinstance(observed, Job):
                        job = observed
                    else:
                        result = observed
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        if self.commands.unanswered.get(intent) is not attempt:
            return
        if isinstance(result, Review):
            del self.commands.unanswered[intent]
            if self.target == target:
                self.changed = difference(attempt.review, result)
            self.refresh(target, "Plan changed. No work submitted.")
        elif (
            isinstance(result, Problem)
            and result.reason in (*REFUSALS, Reason.INTERACTIVE)
            and not attempt.durable
        ):
            del self.commands.unanswered[intent]
            self.refresh(target, explain(result))
        else:
            self.finish(intent, attempt, target, result, notice=notice)
            if job:
                self.launch_session(job, target, offline)

    def finish(
        self,
        intent: Intent,
        attempt: Submission,
        target: Target,
        result: Receipt | Problem,
        *,
        notice: str,
    ) -> None:
        if isinstance(result, Problem) or not attempt.matches(result):
            if self.current() and self.target == target:
                self.notice = (
                    explain(result) if isinstance(result, Problem) else "Receipt identity changed"
                )
                self.app.present()
            return
        del self.commands.unanswered[intent]
        if result.history_cleared:
            self.commands.cleared[result.store, result.digest] = result
            notice = _cleared(result).detail
        else:
            acknowledge(self.app, self.commands.recovery, attempt.durable)
        self.refresh(target, notice)

    def launch_session(self, job: Job, target: Target, offline: bool) -> None:
        commands = self.commands
        if (
            not commands.run_here
            or commands.session_job
            or (target.store, job.id) in commands.pending
            or not can_run_docker_job_here(job, offline)
        ):
            return
        commands.session_job = job
        commands.session_failure = None
        run_here = commands.run_here

        async def run() -> None:
            await commands.run_in_session(run_here, job)
            failure = commands.session_failure
            self.refresh(target, explain(failure[1]) if failure and failure[0] == job else "")

        self.app.run_worker(run(), group="job-session")
