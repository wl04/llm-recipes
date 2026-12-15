"""Review candidate recipe tests and operate on an exact saved batch."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import ClassVar, Literal

import runtime_candidate_tests as candidate
from candidate_test_picker import CandidateTestPicker, CandidateTestSelection
from job_progress_tui import OWNED_JOB_GROUP, JobRecorded
from launcher import refresh_sudo_ticket
from lifecycle_locks import require_data_root
from paths import data_home
from runtime_build_jobs import BuildScope, read_runtime_build
from runtime_build_plan import RuntimeBuildPlan
from runtime_trial_run_tui import RuntimeTrialRunScreen
from runtime_trial_status import TrialHandoff, inspect_trial_handoff, trial_conversion_descriptions
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Input, Select, Static

_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError, TarError, TypeError, KeyError)


def _review_summary(review: candidate.CandidateTestReview) -> str:
    downloads = review.downloads
    sizes = [item.size_bytes for item in downloads]
    total = sum(size for size in sizes if size is not None)
    cost = f"{total:,} bytes" + (" + unknown" if None in sizes else "")
    blocked = any(item.blocks_verification for r in review.recipes for item in r.prerequisites)
    tests = "Blocked" if blocked else f"Up to {len(review.recipes)} GPU tests"
    return f"{tests} · {len(downloads)} downloads · {cost}"


def _review_text(review: candidate.CandidateTestReview) -> str:
    lines = ["Use current passes or test in order. No adoption or persistent service."]
    if review.replace_sha256:
        lines.append("Replaces pending targets; previous results are kept in history.")
    downloads = review.downloads
    if downloads:
        lines.append("\nLocked downloads (shared inputs counted once)")
        for index, source in enumerate(downloads, 1):
            size = source.size_bytes
            cost = f"{size:,} bytes" if size is not None else "unknown size"
            lines.append(f"{index}. {source.path} · {cost}")
    for recipe in review.recipes:
        lines.append(f"\n{recipe.recipe_id} · draft={recipe.draft} · vision={recipe.vision}")
        for item in recipe.prerequisites:
            if item.action != "fetch":
                lines.append(f"{item.action}: {item.summary} — {item.detail}")
            elif item.download in downloads:
                lines.append(f"{item.summary} · download {downloads.index(item.download) + 1}")
        lines.extend(
            trial_conversion_descriptions(review.family, recipe.draft, recipe.prerequisites)
        )
    lines.append("Conversion and test time and disk space are not estimated.")
    lines.extend(
        (
            f"\nCandidate: {review.family}/{review.release}",
            f"Build plan: {review.plan_sha256}",
            f"Installation: {review.scope.prefix} ({review.installation.stamp})",
            f"Data root: {review.data_root} ({review.data_root_identity})",
        )
    )
    if review.attempt is not None:
        lines.append(f"Image: {review.attempt.image_id} · Attempt: {review.attempt.attempt}")
    for recipe in review.recipes:
        lines.extend(
            f"{recipe.recipe_id}/{name}: {digest}" for name, digest in recipe.config_sha256
        )
    return "\n".join(lines)


def _batch_text(batch: candidate.CandidateTestBatch, *, needs_recovery: bool) -> str:
    lines = ["Saved candidate tests", f"Data root: {batch.review.data_root}"]
    if batch.attempt is not None:
        lines.append(f"Image: {batch.attempt.image_id}")
    lines.extend(
        f"{item.recipe_id}: {item.status}" + (f" — {item.detail}" if item.detail else "")
        for item in batch.outcomes
    )
    if batch.progress:
        lines.extend(("", "Recent stages", *batch.progress))
    if batch.stopped:
        lines.append(batch.stopped)
    if needs_recovery:
        lines.append("Test result or cleanup is unconfirmed. If stopped, choose Reconcile.")
    return "\n".join(lines)


class CandidateTestScreen(ModalScreen[candidate.CandidateTestReview | Literal["build"]]):
    BINDINGS: ClassVar = [Binding("escape", "close", "Back")]
    CSS = """
    CandidateTestScreen { align: center middle; }
    #candidate-screen { width: 96%; height: 95%; border: round $accent; padding: 0 1; }
    #candidate-heading { text-style: bold; }
    #candidate-body, #runtime-preview { height: 1fr; }
    #candidate-actions, #candidate-tools { height: 1; }
    #candidate-tools Button { min-width: 0; margin-right: 1; }
    #candidate-adoption { height: 1; }
    #candidate-adoption Select { width: 1fr; }
    #candidate-actions Button { min-width: 0; margin-right: 1; }
    #candidate-status { height: auto; max-height: 3; }
    #candidate-review { height: auto; }
    """

    def __init__(
        self,
        plan: RuntimeBuildPlan,
        *,
        existing: candidate.CandidateTestAttempt | None = None,
        identifier: str | None = None,
        is_current: Callable[[], bool] | None = None,
        build_summary: str = "",
        build_details: str = "",
    ) -> None:
        super().__init__()
        self._plan = plan
        self._scope = BuildScope(plan.source.checkout, plan.prefix)
        self._existing = existing
        self._identifier = existing.identifier if existing else identifier
        self._is_current = is_current
        self._build_summary = build_summary
        self._suspended = False
        self._build_details = build_details
        self._batch: candidate.CandidateTestBatch | None = None
        self._prior: candidate.CandidateTestBatch | None = None
        self._needs_recovery = False
        self._testing = False
        self._other_writer = False
        self._waiting_for_build = False
        self._adoptions: dict[str, TrialHandoff] = {}
        self._review: candidate.CandidateTestReview | None = None
        self._reviewed_selection: CandidateTestSelection | None = None
        self._revision = 0
        self._unavailable = False
        self.busy = self._identifier is not None

    def compose(self) -> ComposeResult:
        with Vertical(id="candidate-screen"):
            building = bool(self._build_summary)
            heading = self._build_summary.splitlines()[0] if building else "Candidate recipe tests"
            if self._existing is not None:
                heading = f"Test {self._plan.family} · {self._existing.image_id[7:19]}"
            yield Static(heading, id="candidate-heading", markup=False)
            yield Static("", id="candidate-status", markup=False)
            with VerticalScroll(id="runtime-preview" if building else "candidate-body"):
                if building:
                    yield Static(self._build_summary.splitlines()[1], markup=False)
                    yield Static("Untagged image · No adoption · Build only needs no GPU")
                picker = CandidateTestPicker(
                    self._plan.prefix / "app/recipes",
                    self._plan.prefix,
                    self._plan.family,
                    data_home(),
                    autostart=self._identifier is None,
                )
                picker.display = not self.busy
                yield picker
                yield Static("", id="candidate-review", markup=False)
                if building:
                    with Collapsible(title="Build details and pins", id="runtime-preview-details"):
                        yield Static(
                            self._build_summary, id="runtime-preview-summary", markup=False
                        )
                        yield Static(self._build_details, id="runtime-review", markup=False)
            with Horizontal(id="candidate-adoption"):
                yield Select[str](
                    [], prompt="Verified recipe", id="candidate-adoption-recipe", compact=True
                )
                yield Button(
                    "Use for this recipe…", id="candidate-use", compact=True, disabled=True
                )
            with Horizontal(id="candidate-tools"):
                yield Button("Authenticate", id="candidate-auth", compact=True)
                yield Button("Review failed", id="candidate-preview", compact=True, disabled=True)
                yield Button("New tests…", id="candidate-new", compact=True)
            with Horizontal(id="candidate-actions"):
                back = "runtime-review-back" if building else "candidate-back"
                yield Button("Back", id=back, compact=True, classes="candidate-return")
                if building:
                    yield Button("Build only", id="runtime-build", compact=True, variant="primary")
                yield Button("Continue", id="candidate-continue", compact=True, disabled=True)
                yield Button("Reconcile", id="candidate-reconcile", compact=True, disabled=True)
                yield Button("Approve tests", id="candidate-approve", compact=True, disabled=True)

    def on_mount(self) -> None:
        self._update_buttons()
        if self._identifier is not None:
            self._read_saved(self._identifier)
            self.set_interval(1, self._poll_batch)

    def _poll_batch(self) -> None:
        if (
            self.app.screen is self
            and self._identifier is not None
            and not self.busy
            and (self._other_writer or self._waiting_for_build)
        ):
            self.busy = True
            self._read_saved(self._identifier)

    @work
    async def _read_saved(self, identifier: str) -> None:
        await self._load_batch(identifier)

    def _show_saved(self) -> None:
        picker = self.query_one(CandidateTestPicker)
        picker.display = not self._unavailable and self._batch is None
        if picker.display:
            picker.start_observing()
        if self._batch is not None:
            self.query_one("#candidate-review", Static).update(
                _batch_text(self._batch, needs_recovery=self._needs_recovery)
            )
            if self._batch.pending and self._existing is None and not self._needs_recovery:
                self._status("The approved build must succeed before its tests can start.")
        recipes = self.query_one("#candidate-adoption-recipe", Select)
        selected = recipes.value
        recipes.set_options((recipe, recipe) for recipe in self._adoptions)
        if isinstance(selected, str) and selected in self._adoptions:
            recipes.value = selected
        elif len(self._adoptions) == 1:
            recipes.value = next(iter(self._adoptions))
        self._update_buttons()

    def _status(self, text: str) -> None:
        self.query_one("#candidate-status", Static).update(text)

    def _selection(self) -> CandidateTestSelection:
        return self.query_one(CandidateTestPicker).selection

    def _can_approve(self) -> bool:
        return (
            not self.busy
            and not self._suspended
            and not self._other_writer
            and self._review is not None
            and (self._reviewed_selection is None or self._reviewed_selection == self._selection())
            and (self._is_current is None or self._is_current())
            and not any(
                item.blocks_verification
                for target in self._review.recipes
                for item in target.prerequisites
            )
        )

    def _update_buttons(self) -> None:
        batch = self._batch
        revisable = bool(batch and self._existing and not self._needs_recovery)
        new = self.query_one("#candidate-new", Button)
        new.display = revisable and not self._other_writer
        new.disabled = self.busy or not new.display
        new.label = "Revise tests…" if batch and batch.pending else "New tests…"
        failed = (
            {item.recipe_id for item in batch.outcomes if item.status == "failed"}
            if batch
            else set()
        )
        retry = bool(
            batch
            and revisable
            and not batch.pending
            and any(recipe.recipe_id in failed for recipe in batch.review.recipes)
        )
        preview = self.query_one("#candidate-preview", Button)
        preview.label = "Review failed" if retry else "Recheck"
        preview.display = retry or (batch is None and bool(self._selection().recipe_ids))
        preview.disabled = self.busy or self._other_writer or not preview.display
        resume = self.query_one("#candidate-continue", Button)
        resume.display = bool(self._batch and self._batch.pending and not self._needs_recovery)
        resume.disabled = self.busy or self._other_writer or self._existing is None
        reconcile = self.query_one("#candidate-reconcile", Button)
        reconcile.display = self._batch is not None and self._needs_recovery
        reconcile.disabled = self.busy or self._other_writer
        approve = self.query_one("#candidate-approve", Button)
        approve.label = (
            f"{'Build & test' if self._identifier is None else 'Test'} {len(self._review.recipes)}"
            if self._review is not None
            else "Approve tests"
        )
        approve.disabled = not self._can_approve()
        approve.display = self._review is not None or self._batch is None
        back = self.query_one(".candidate-return", Button)
        back.disabled = self.busy and not self._testing
        back.label = "Hide progress" if self._testing else "Back"
        self.query_one("#candidate-auth", Button).disabled = self.busy or self._other_writer
        adoption = self.query_one("#candidate-adoption", Horizontal)
        adoption.display = (
            bool(self._adoptions)
            and not self.busy
            and not self._other_writer
            and self._review is None
        )
        self._update_adoption_button()

    @on(Select.Changed, "#candidate-adoption-recipe")
    def _update_adoption_button(self) -> None:
        recipe = self.query_one("#candidate-adoption-recipe", Select).value
        self.query_one("#candidate-use", Button).disabled = (
            self.busy or not isinstance(recipe, str) or recipe not in self._adoptions
        )

    @on(Button.Pressed, "#candidate-use")
    def _review_adoption(self) -> None:
        batch = self._batch
        recipe = self.query_one("#candidate-adoption-recipe", Select).value
        if (
            batch is None
            or batch.attempt is None
            or self.busy
            or self._review is not None
            or not isinstance(recipe, str)
        ):
            return
        report = self._adoptions.get(recipe)
        if report is None or not report.adopt_command or report.data_root is None:
            return

        def still_current() -> bool:
            return self in self.app.screen_stack and self._batch == batch and not self.busy

        def revalidate() -> bool:
            try:
                current = candidate.read_candidate_tests(self._scope, batch.identifier)
                return current == batch and self._available_adoptions(current).get(recipe) == report
            except _ERRORS:
                return False

        device, inode = batch.review.data_root_identity
        command = (
            *report.adopt_command[:-1],
            "--adoption-scope",
            batch.attempt.attempt,
            batch.review.installation.stamp,
            str(device),
            str(inode),
            "adopt",
        )

        self.app.push_screen(
            RuntimeTrialRunScreen(
                "adopt",
                command,
                f"{batch.review.family}/{batch.review.release}",
                recipe,
                str(report.data_root),
                still_current,
                existing_image=report.existing_image,
                revalidate=revalidate,
            ),
            self._adoption_closed,
        )

    def _adoption_closed(self, attempted: bool | None) -> None:
        if attempted and self._batch is not None:
            self.busy = True
            self._update_buttons()
            self._read_saved(self._batch.identifier)

    def _available_adoptions(self, batch: candidate.CandidateTestBatch) -> dict[str, TrialHandoff]:
        if batch.attempt is None or batch.attempt != self._existing:
            return {}
        if candidate.candidate_tests_active(
            self._scope, batch.identifier
        ) or candidate.candidate_recovery_pending(batch):
            return {}
        require_data_root(batch.review.data_root, batch.review.data_root_identity)
        available = {}
        for item in batch.outcomes:
            if item.status != "passed":
                continue
            report = inspect_trial_handoff(
                self._scope.prefix / "app",
                self._scope,
                batch.identifier,
                item.recipe_id,
                batch.review.data_root,
            )
            if (
                report.installation == batch.review.installation
                and report.verification_current
                and report.adopt_command
            ):
                available[item.recipe_id] = report
        return available

    @on(CandidateTestPicker.Changed)
    def _inputs_changed(self) -> None:
        if self._batch is not None:
            return
        self._revision += 1
        self._review = None
        self._reviewed_selection = None
        self.query_one("#candidate-review", Static).update("")
        if not self.busy:
            self._review_selection()
        self._update_buttons()

    def _review_selection(self) -> None:
        selection = self._selection()
        if not selection.recipe_ids:
            self._status("")
            return
        self._status("Reviewing local inputs…")
        self._preview(selection, self._revision)

    @on(Button.Pressed, "#runtime-build")
    def _build_only(self) -> None:
        if not self._build_summary:
            return
        valid = not self._suspended and self._is_current is not None and self._is_current()
        self.dismiss("build" if valid else None)

    def action_close(self) -> None:
        if not self.busy or self._testing:
            self.dismiss()

    @on(
        Button.Pressed,
        "#runtime-review-back, #candidate-back, #candidate-auth, #candidate-preview, "
        "#candidate-approve, #candidate-continue, #candidate-reconcile",
    )
    def _pressed(self, event: Button.Pressed) -> None:
        if event.button.id in {"runtime-review-back", "candidate-back"}:
            self.action_close()
            return
        if self.busy or self._other_writer:
            return
        match event.button.id:
            case "candidate-auth":
                self._authenticate()
            case "candidate-preview" if not event.button.disabled:
                self.busy = True
                self._review = None
                self._status("Reviewing local inputs…")
                self._update_buttons()
                self._preview(self._selection() if self._batch is None else None, self._revision)
            case "candidate-approve" if self._can_approve() and self._review is not None:
                if self._identifier is None:
                    self.dismiss(self._review)
                else:
                    self._start(self._review)
            case "candidate-continue" if not event.button.disabled and self._batch is not None:
                self._start(None)
            case "candidate-reconcile" if self._batch is not None and self._needs_recovery:
                self.busy = True
                self._status("Checking saved completion evidence…")
                self._update_buttons()
                self._reconcile(self._batch)

    @on(Button.Pressed, "#candidate-new")
    def _revise(self) -> None:
        if self.busy or self._other_writer or self._needs_recovery or not self._batch:
            return
        self._prior, self._batch = self._batch, None
        self._adoptions.clear()
        self._review = None
        self._reviewed_selection = None
        root = self.query_one("#candidate-data-root", Input)
        root.value = str(self._prior.review.data_root)
        root.disabled = True
        self.query_one("#candidate-review", Static).update("")
        self._show_saved()
        self._inputs_changed()

    def _authenticate(self) -> None:
        self._revision += 1
        self._review = None
        self._reviewed_selection = None
        if self._batch is None:
            self.query_one("#candidate-review", Static).update("")
        else:
            self.query_one("#candidate-review", Static).update(
                _batch_text(self._batch, needs_recovery=self._needs_recovery)
            )
        self._update_buttons()
        try:
            with self.app.suspend():
                refresh_sudo_ticket()
        except _ERRORS as error:
            self._status(f"Could not authenticate: {error}")
        else:
            self._status("Authenticated. Review tests again or continue the saved approval.")

    @work(exclusive=True, group="input-review")
    async def _preview(self, selection: CandidateTestSelection | None, revision: int) -> None:
        error = ""
        review = None
        try:
            if selection is not None:
                await asyncio.sleep(0.15)  # Coalesce typing and multi-selection events.
            review = await asyncio.to_thread(self._inspect, selection)
            text = _review_text(review)
        except _ERRORS as problem:
            review = None
            text = ""
            error = f"Cannot review tests: {problem}"
        if self._revision != revision:
            return
        self.busy = False
        self._review = review
        self._reviewed_selection = selection
        self._status(_review_summary(review) if review is not None else error)
        self.query_one("#candidate-review", Static).update(text)
        self._update_buttons()

    def _inspect(self, selection: CandidateTestSelection | None) -> candidate.CandidateTestReview:
        if selection is None:
            if self._batch is None:
                raise ValueError("No saved batch to retry")
            return candidate.review_candidate_test_retry(self._batch)
        if not selection.data_root.strip():
            raise ValueError("Choose an existing data root")
        root = Path(selection.data_root)
        if self._existing is None:
            return candidate.review_candidate_test_plan(self._plan, selection.recipe_ids, root)
        review = candidate.review_candidate_tests(
            self._scope.prefix / "app",
            self._scope,
            self._existing.identifier,
            selection.recipe_ids,
            root,
            replace_batch=self._prior,
        )
        if review.attempt != self._existing or review.plan_sha256 != self._plan.fingerprint:
            raise ValueError("Candidate changed; reopen the build job")
        return review

    def _start(self, review: candidate.CandidateTestReview | None) -> None:
        identifier = self._identifier
        if identifier is None:
            return
        self.busy = True
        self._testing = True
        self._status("Running approved tests sequentially…")
        self._update_buttons()
        app = self.app
        app.run_worker(self._run(app, identifier, review), group=OWNED_JOB_GROUP)

    async def _run(
        self, app: App[object], identifier: str, review: candidate.CandidateTestReview | None
    ) -> None:
        try:
            batch = (
                self._batch
                if review is None
                else await asyncio.to_thread(candidate.approve_candidate_tests, review)
            )
            if batch is None:
                raise ValueError("No approved batch")
            app.post_message(JobRecorded())
            result = await asyncio.to_thread(
                candidate.run_candidate_tests, batch, noninteractive=True
            )
            message = result.stopped or "Candidate tests finished."
        except _ERRORS as error:
            message = f"Cannot run tests: {error}"
        self._testing = False
        if self not in app.screen_stack:
            app.notify(message, title="Candidate test job")
            return
        self._status(message)
        self._review = None
        self._reviewed_selection = None
        await self._load_batch(identifier)

    @work
    async def _reconcile(self, batch: candidate.CandidateTestBatch) -> None:
        try:
            await asyncio.to_thread(candidate.reconcile_candidate_tests, batch)
        except _ERRORS as error:
            self._status(f"Candidate tests remain unresolved: {error}")
        else:
            self._status("Recovered the saved test state. No tests started.")
        await self._load_batch(batch.identifier)

    async def _load_batch(self, identifier: str) -> None:
        self._needs_recovery = False
        self._adoptions = {}
        was_active = self._other_writer
        self._other_writer = False
        try:
            self._batch = await asyncio.to_thread(
                candidate.read_candidate_tests, self._scope, identifier
            )
            if self._existing is None:
                await self._observe_build(identifier)
        except FileNotFoundError:
            self._batch = None
            self._unavailable = self._existing is None
            if self._unavailable:
                self._status("No saved candidate batch for this job.")
        except _ERRORS as error:
            self._unavailable = True
            self._batch = None
            self._status(f"Cannot read saved tests: {error}")
        else:
            try:
                self._other_writer = await asyncio.to_thread(
                    candidate.candidate_tests_active, self._scope, identifier
                )
                self._needs_recovery = await asyncio.to_thread(
                    candidate.candidate_recovery_pending, self._batch
                )
            except _ERRORS as error:
                self._needs_recovery = True
                self._status(f"Cannot inspect candidate recovery evidence: {error}")
            else:
                if not self._needs_recovery and not self._other_writer:
                    try:
                        self._adoptions = await asyncio.to_thread(
                            self._available_adoptions, self._batch
                        )
                    except _ERRORS as error:
                        self._status(f"Cannot check adoption eligibility: {error}")
        if self._other_writer:
            self._status("Approved tests are running. Results update here.")
        elif was_active:
            self._status("The test writer stopped. Check the saved results and recovery status.")
        self.busy = False
        self._show_saved()

    async def _observe_build(self, identifier: str) -> None:
        self._waiting_for_build = False
        plan, job = await asyncio.to_thread(read_runtime_build, self._scope, identifier)
        if plan != self._plan:
            raise ValueError("Build approval changed; reopen the test job")
        self._waiting_for_build = job.state in {"approved", "running"}
        if job.state == "succeeded" and job.attempt is not None and job.image_id is not None:
            self._existing = candidate.CandidateTestAttempt(identifier, job.attempt, job.image_id)
