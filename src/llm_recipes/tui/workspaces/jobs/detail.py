"""Inspect an admitted job without taking ownership of its execution."""

import asyncio
import time

from llm_recipes.application.contracts import Job
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.logs.view import Logs
from llm_recipes.tui.navigation.dialogs import Decision, Result
from llm_recipes.tui.navigation.registry import DECISIONS, Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.identity import Launch
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, eligible
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, job_text, launched, report_target


class JobDetail(Inspection[Job]):
    BINDINGS = bindings("job")

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        target: Target,
        offline: bool,
        *,
        screen_id: str | None = None,
        expected_digest: str = "",
    ) -> None:
        super().__init__(
            "job", reads, offline, self.inspect_job, self.show_job, screen_id=screen_id
        )
        self.commands = commands
        self.target = target
        self.identity = (target.store, target.key)
        self.expected_digest = expected_digest
        self.job: Job | None = None
        self.challenge_for: Job | None = None
        self.expanded = False
        self.outcome = ""

    def inspect_job(self) -> Job:
        job = self.commands.inspect(self.target)
        if self.expected_digest and job.review.digest != self.expected_digest:
            raise Problem(Reason.CHANGED, "Job no longer matches the import receipt")
        return job

    @property
    def polling(self) -> bool:
        return self.job is not None and not self.job.state.terminal and not self.pending

    def receive(self, result: Job | Problem) -> None:
        if isinstance(result, Problem):
            self.job = None
        super().receive(result)

    def show_job(self, job: Job) -> None:
        self.job = job
        actions = eligible(job, self.offline) if self.identity not in self.commands.pending else ()
        if self.commands.launches and launched(job):
            actions += ("instance",)
        if self.commands.performance and report_target(job):
            actions += ("results",)
        resumable = "resume_queued" in actions
        if self.challenge_for != job or not resumable:
            self.challenge_for = None
        if self.challenge_for and self.reads.authenticate:
            actions = tuple("reauthenticate" if a == "resume_queued" else a for a in actions)
        self.present(
            job_text(job, time.time(), expanded=self.expanded, resumable=resumable),
            self.outcome or STATUS[job.state],
            "warning" if self.outcome else "normal",
            actions=("steps", *actions),
        )
        self.reads.schedule(self.polling)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        job = self.job
        if item.id == "job.results" and job and self.commands.performance:
            from llm_recipes.tui.workspaces.results import Results

            if target := report_target(job):
                self.reads.stop()
                screen = Results(self.reads, self.commands.performance, self.offline, target=target)
                self.app.push_screen(screen, self.restore)
            return
        if item.id == "job.instance" and job and self.commands.launches and (key := launched(job)):
            self.reads.stop()
            launch = Launch(self.target.store, key)
            logs = Logs(self.reads, *self.commands.launches, launch, self.offline)
            self.app.push_screen(logs, self.restore)
            return
        if item.context != "eligible job" or job is None:
            if item.command == "refresh":
                self.outcome = ""
            super().dispatch(item)
        elif item.command == "steps":
            self.expanded = not self.expanded
            self.show_job(job)
        elif item.command == "reauthenticate" and self.challenge_for == job:
            self.reads.stop()
            error = self.reads.challenge()
            if self.active and error:
                self.outcome = error
                self.show_job(job)
            elif self.active and item.availability(self.context):
                self.request_command("resume_queued", job)
        elif item.destination == "review":
            self.reads.stop()
            review = ReviewScreen(
                self.reads,
                self.commands,
                self.target,
                self.offline,
                lambda: self.commands.retry(self.target, job, self.offline),
                retry=job,
            )
            self.app.push_screen(review, self.return_from_review)
        elif item.destination in DECISIONS:
            self.reads.stop()
            warning = (
                "Request cancellation? Completed effects remain. Wait for confirmed stop."
                if item.destination == "cancel"
                else "Check ownership and record confirmed effects? This does not retry work."
            )
            text = "\n".join(
                (
                    warning,
                    plain(f"Job: {job.id} / Revision: {job.revision}"),
                    plain(f"{job.review.operation}: {job.review.target}"),
                    plain(f"Store: {job.review.store}"),
                )
            )
            self.app.push_screen(Decision(item.destination, text=text), self.confirm)
        else:
            self.request_command(item.command, job)

    def return_from_review(self, result: Result | None) -> None:
        if result and result.action.id == "review.job" and self.active:
            target = Target(self.target.store, result.value, "")
            detail = JobDetail(
                self.reads,
                self.commands,
                target,
                self.offline,
                screen_id=f"job-{len(self.app.screen_stack)}",
            )
            self.app.push_screen(detail, self.restore)
        else:
            self.reload()

    def confirm(self, result: Result | None) -> None:
        if result and self.job:
            self.request_command(result.action.command, self.job)
        else:
            self.reload()

    def request_command(self, action: str, job: Job) -> None:
        if (
            not self.active
            or self.identity in self.commands.pending
            or action not in eligible(job, self.offline)
        ):
            return
        self.reads.stop()
        self.pending = True
        self.commands.pending.add(self.identity)
        self.outcome = ""
        self.challenge_for = None
        self.present(job_text(job, time.time(), expanded=self.expanded), "Request in progress…")
        self.app.run_worker(self.run_command(action, job), group="job-commands")

    async def run_command(self, action: str, job: Job) -> None:
        try:
            result: Job | Problem = await asyncio.to_thread(
                self.commands.execute, action, self.target, job, self.offline
            )
        except Problem as error:
            result = error
        finally:
            self.pending = False
            self.commands.pending.discard(self.identity)
        if isinstance(result, Problem):
            self.outcome = explain(result)
            if action == "resume_queued" and result.reason == Reason.INTERACTIVE:
                self.challenge_for = job
        if not self.is_mounted or not self.active:
            return
        if isinstance(result, Problem):
            self.present(self.outcome, "Checking current job…", "warning")
            self.reload()
        else:
            self.show_job(result)
