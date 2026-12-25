"""Read-only modes within the Jobs workspace; opening a Job uses its existing detail."""

import time
from dataclasses import dataclass
from typing import Literal

from rich.text import Text
from textual.widgets import Input

from llm_recipes.application.contracts import Job, Receipt, Row, Snapshot, Workspace
from llm_recipes.application.jobs.recovery import (
    Attempt,
    Cursor,
    JobPage,
    Recovery,
    RecoveryResult,
    RecoveryState,
)
from llm_recipes.application.models.importing import IMPORT
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.inventory import InventoryTable, Target, plain
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, receipt_text, timestamp

type Mode = Literal["attention", "history", "lookup"]

_NAMES = {"attention": "Needs attention", "history": "Retained history", "lookup": "Find receipt"}


@dataclass(frozen=True, slots=True)
class Query:
    mode: Mode
    store: str
    text: str
    cursor: Cursor | None


@dataclass(frozen=True, slots=True)
class Page:
    jobs: JobPage
    attempts: tuple[Attempt, ...] = ()


def cleared_receipt_text(receipt: Receipt, *, model_import: bool) -> str:
    operation = "Model import" if model_import else "Submission"
    return (
        f"{receipt_text(receipt)}\n{operation} was accepted, not necessarily completed.\n"
        f"Job details unavailable. Recorded disposition: {plain(receipt.disposition)}."
    )


class JobBrowser:
    def __init__(self, recovery: Recovery) -> None:
        self.recovery = recovery
        self.table = InventoryTable(Workspace.JOBS, subject="job-browser")
        self.field = Input(id="job-search", max_length=128, compact=True)
        self.field.display = self.table.display = False
        self.mode: Mode | None = None
        self.origin: Snapshot | None = None
        self.text = ""
        self.cursors: list[Cursor | None] = [None]
        self.next_cursor: Cursor | None = None
        self.attempts: dict[str, Attempt] = {}
        self.jobs: dict[str, Job] = {}
        self.checked: tuple[str, Attempt | None, RecoveryResult] | None = None
        self.error = ""
        self.pending = False

    @property
    def query(self) -> Query | None:
        if not self.mode or not self.origin:
            return None
        return Query(self.mode, self.origin.store, self.text, self.cursors[-1])

    def show(self, mode: Mode | None, origin: Snapshot | None = None) -> None:
        self.mode = mode
        self.origin = origin
        self.text = self.field.value = ""
        self.field.placeholder = (
            "Enter an external CLI submission key"
            if mode == "lookup"
            else "Search by operation, target, state or Job ID"
        )
        self.field.display = mode in ("history", "lookup")
        self.table.display = mode in ("attention", "history")
        self.reset_page()

    def reset_page(self) -> None:
        self.cursors[:] = [None]
        self.next_cursor = None
        self.attempts.clear()
        self.jobs.clear()
        self.checked = None
        self.error = ""
        if self.origin:
            self.table.observe(self._snapshot(()))
            self.table.missing = None

    def change_page(self, *, forward: bool) -> None:
        if forward and self.next_cursor is not None:
            self.cursors.append(self.next_cursor)
        elif not forward and len(self.cursors) > 1:
            self.cursors.pop()
        if self.origin:
            self.table.observe(self._snapshot(()))
            self.table.missing = None
        self.checked = None

    def read(self, query: Query) -> Page:
        if query.mode == "attention":
            attempts = self.recovery.entries(query.store) if query.cursor is None else ()
            return Page(self.recovery.jobs.attention(query.store, after=query.cursor), attempts)
        return Page(self.recovery.jobs.search_history(query.store, query.text, after=query.cursor))

    def _snapshot(self, rows: tuple[Row, ...]) -> Snapshot:
        if self.origin is None:
            raise ValueError("Jobs mode has no store")
        return Snapshot(
            Workspace.JOBS,
            self.origin.store,
            "browser",
            time.time(),
            rows,
            offline=self.origin.offline,
        )

    def present_page(self, page: Page | Problem) -> None:
        self.pending = False
        if isinstance(page, Problem):
            self.error = explain(page)
            self.table.observe(self._snapshot(()))
            self.jobs.clear()
            self.attempts.clear()
            self.checked = None
            self.next_cursor = None
            return
        self.error = ""
        self.attempts = {f"submission:{item.scope}": item for item in page.attempts}
        self.jobs = {job.id: job for job in page.jobs.jobs}
        self.next_cursor = page.jobs.next_cursor
        rows = [
            Row(
                key,
                item.submission_id,
                item.operation,
                "Unanswered submission",
                timestamp(item.started_at),
            )
            for key, item in self.attempts.items()
        ]
        rows.extend(
            Row(
                job.id,
                str(job.revision),
                job.review.operation,
                STATUS[job.state],
                job.review.target,
            )
            for job in self.jobs.values()
        )
        scroll = self.table.scroll_y
        self.table.observe(self._snapshot(tuple(rows)))
        self.table.scroll_to(y=scroll, animate=False)

    @property
    def polling(self) -> bool:
        return self.mode == "attention" and any(
            not job.state.terminal for job in self.jobs.values()
        )

    @property
    def dirty(self) -> bool:
        return self.field.display and self.text != self.field.value.strip()

    @property
    def selected_key(self) -> str:
        if self.mode == "lookup":
            return self.text
        if self.table.selected and not self.table.loading:
            return self.table.selected.key
        return ""

    @property
    def selected_attempt(self) -> Attempt | None:
        return self.attempts.get(self.selected_key)

    @property
    def result(self) -> RecoveryResult | None:
        if self.checked and not self.dirty:
            key, attempt, result = self.checked
            if (key, attempt) == (self.selected_key, self.selected_attempt):
                return result
        return None

    @property
    def cleared_import(self) -> Receipt | None:
        result, attempt = self.result, self.selected_attempt
        if (
            not (self.pending or self.error)
            and attempt
            and attempt.operation == IMPORT
            and result
            and result.state == RecoveryState.CLEARED
        ):
            return result.receipt
        return None

    @property
    def destination(self) -> tuple[Target, str, Receipt | None] | None:
        if self.pending or self.dirty or self.error:
            return None
        result = self.result
        job = result.job if result else self.jobs.get(self.selected_key)
        if job:
            target = Target(job.review.store, job.id, str(job.revision))
            return target, job.review.digest, result.receipt if result else None
        return None

    def actions(self) -> tuple[str, ...]:
        if not self.mode:
            return ()
        actions = ["job_recent"]
        if self.mode != "attention":
            actions.append("job_attention")
        if self.mode != "history":
            actions.append("job_history")
        if self.mode != "lookup":
            actions.append("job_lookup")
        if self.pending:
            return tuple(actions)
        if self.mode == "history" or (self.mode == "lookup" and self.field.value.strip()):
            actions.append("job_query")
        if self.cleared_import:
            actions.append("job_inspect_models")
        elif self.selected_attempt:
            actions.append("job_check")
        if self.selected_attempt and self.result and not self.error:
            if self.result.state == RecoveryState.ABSENT:
                actions.append("job_abandon")
            elif self.result.receipt:
                actions.append("job_acknowledge")
        if not self.dirty and len(self.cursors) > 1:
            actions.append("job_previous")
        if not self.dirty and self.next_cursor:
            actions.append("job_next")
        return tuple(actions)

    def summary(self) -> tuple[Text, str, str]:
        label = _NAMES[self.mode] if self.mode else "Jobs"
        attempt = self.selected_attempt
        key = attempt.submission_id if attempt else self.text if self.mode == "lookup" else ""
        submission = (
            f"{plain(f'Store: {self.origin.store}')}\n{plain(f'Submission: {key}')}\n"
            if key and self.origin
            else ""
        )
        if self.pending:
            return Text(submission), f"{label} / Checking…", "normal"
        if self.dirty:
            return Text("Submit the search to update the result."), label, "normal"
        if self.error:
            if (result := self.result) and result.receipt and result.receipt.history_cleared:
                submission = receipt_text(result.receipt) + "\n"
            return Text(submission + self.error), f"{label} / Unavailable", "warning"
        if result := self.result:
            if receipt := result.receipt:
                if result.state == RecoveryState.CLEARED:
                    body = cleared_receipt_text(
                        receipt, model_import=bool(attempt and attempt.operation == IMPORT)
                    )
                    return Text(body), str(result.state), "warning"
                name = result.job.review.target if result.job else "Original submission"
                return (
                    Text(
                        submission + plain(f"{name}\nJob: {receipt.job_id} / {receipt.disposition}")
                    ),
                    str(result.state),
                    "success",
                )
            messages = {
                RecoveryState.ABSENT: "Nothing was admitted. Return to the same review.",
                RecoveryState.STALE: "Refresh Needs attention before reviewing again.",
                RecoveryState.NO_RECEIPT: "Check the submission key and the selected store.",
                RecoveryState.WRONG_STORE: "Return to the original store to verify the outcome.",
            }
            body = messages.get(result.state, "Check again before approving.")
            return Text(submission + body), str(result.state), "warning"
        if attempt:
            body = submission + plain(f"{attempt.operation} / {timestamp(attempt.started_at)}")
            return Text(body), "Check the original submission", "warning"
        if job := self.jobs.get(self.selected_key):
            ended = f" / {timestamp(job.ended_at)}" if job.ended_at is not None else ""
            return (
                Text(plain(f"{job.review.target}\nAttempt {job.attempt}{ended} / {job.id}")),
                f"{STATUS[job.state]} / Open job for next action",
                "normal",
            )
        if self.table.missing and self.mode != "lookup":
            return Text("Select a different row or refresh."), "Selection unavailable", "warning"
        if self.mode == "lookup":
            return Text("Enter a CLI key. Lookup cannot start work."), label, "normal"
        return Text("No matching Jobs or submissions."), label, "normal"
