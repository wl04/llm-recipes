"""Discover, review and explicitly admit a local model import on one screen."""

import asyncio
import shlex
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.timer import Timer
from textual.widgets import Input, Select, Static

from llm_recipes.application.contracts import Job, Receipt, Snapshot
from llm_recipes.application.jobs.recovery import (
    Attempt,
    Intent,
    Recovery,
    RecoveryResult,
    RecoveryState,
)
from llm_recipes.application.models.importing import IMPORT, REGISTER, TRANSFER, import_request
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.naming import Discovery, display_name
from llm_recipes.application.models.registration import Models
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action, owned
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.submission import (
    REFUSALS,
    StaleSubmission,
    Submission,
    acknowledge,
    submission_identity,
)
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import open_receipted_job
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, progress_label, receipt_text

VIEW = "import_gguf"
TRANSFER_ACTIONS = tuple(item for item in owned(VIEW) if item.context == "import mode")
DEBOUNCE_SECONDS = 0.25
POLL_SECONDS = 0.5


@dataclass(slots=True)
class ImportSubmission(Submission):
    outcome: Receipt | Review | Problem | None = None


def _paths(text: str) -> tuple[Path, ...]:
    try:
        parts = shlex.split(text)
    except ValueError as error:
        raise Problem(Reason.INVALID, "Finish quoting paths that contain spaces") from error
    paths = tuple(Path(part) for part in parts)
    if not paths or any(
        not part.isprintable() or not path.is_absolute()
        for part, path in zip(parts, paths, strict=True)
    ):
        raise Problem(
            Reason.INVALID, "Enter absolute paths, quoting each path that contains spaces"
        )
    return paths


def _discover(models: Models, paths: tuple[Path, ...]) -> Discovery:
    try:
        return models.discover_import(paths)
    except OSError as error:
        raise Problem(Reason.UNAVAILABLE, "Cannot read the local model paths") from error


def _effects(mode: str, review: Review) -> str:
    count = sum(step.kind == TRANSFER for step in review.steps)
    size = dict(review.facts)["bytes_to_copy"]
    paths = "path" if count == 1 else "paths"
    effect = {
        "move": f"Move removes {count} original {paths}; {size} B copied.",
        "copy": f"Copy: {size} B; originals stay; managed bytes are independent.",
        "symlink": f"Symlink: {size} B copied; the external target must stay available.",
        "hard-link": f"Hard link: {size} B copied; shared file; needs filesystem support.",
    }
    return effect[mode]


def _mapping(step: Step) -> str:
    inputs = dict(step.inputs)
    if step.kind == REGISTER:
        return plain(f"Register model: {inputs['name']}")
    text = f"{inputs['source']} → {step.target}"
    if blob := inputs.get("blob"):
        text += f"\nPinned cache blob: {blob}"
    return plain(text)


class ImportModel(Inspection[Discovery]):
    BINDINGS = bindings(VIEW)
    AUTO_FOCUS = "#import-gguf-paths"
    DEFAULT_CSS = """
    ImportModel .import-form {
        width: 100%; max-width: 120; height: 100%; padding: 0 1; background: $panel;
    }
    ImportModel .import-hint { height: auto; }
    ImportModel VerticalScroll { height: 1fr; }
    """

    def __init__(
        self, reads: Reads, commands: JobCommands, models: Models, snapshot: Snapshot
    ) -> None:
        super().__init__(VIEW, reads, snapshot.offline, self.discover, self.show_discovery)
        self.commands = commands
        self.models = models
        self.snapshot = snapshot
        self.path = Input(
            placeholder="/model-folder or '/path with spaces/model-file'", id="import-gguf-paths"
        )
        self.choice = Select[str](
            [], prompt="Choose one complete variant", id="import-gguf-variant"
        )
        self.choice.display = False
        self.display_name = Input(placeholder="Display name", id="import-model-name")
        self.display_name.border_title = "Display name"
        self.display_name.display = False
        self.viewport = VerticalScroll(self.body)
        self.debounce: Timer | None = None
        self.job_poll: Timer | None = None
        # Do not allow a new draft to bypass an unanswered submission on this store.
        self.intent: Intent = (snapshot.store, IMPORT, VIEW)
        self.saved_attempt: Attempt | None = None
        self.absent_attempt: Attempt | None = None
        self.receipt_attempt: Attempt | None = None
        self.journal_checked = commands.recovery is None
        self.path.disabled = not self.journal_checked
        self.receipt: Receipt | None = None
        self.terminal = False
        self.result: Discovery | None = None
        self.path_text = ""
        self.paths: tuple[Path, ...] = ()
        self.keys: tuple[str, ...] = ()
        self.variant_lost = False
        self.name_variant = ""
        self.mode = "move"
        self.previews: tuple[Review | Problem, ...] = ()
        self.reviewed: dict[str, Review] = {}
        self.reviewed_input: tuple[tuple[Path, ...], str, str] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="import-form"):
            yield Static("Import Model", classes="title")
            yield Static(
                "Enter one model folder or all files in a set. Quote paths with spaces.",
                classes="import-hint",
            )
            yield self.path
            yield self.choice
            yield self.display_name
            yield self.viewport
            yield self.bar

    def discover(self) -> Discovery:
        return _discover(self.models, self.paths)

    @property
    def selected(self) -> str:
        selected = self.choice.value
        return selected if isinstance(selected, str) and selected in self.keys else ""

    def review_input(self) -> tuple[tuple[Path, ...], str, str]:
        key = self.selected
        return self.paths, key, self.display_name.value if key == self.name_variant else ""

    def bind_name(self, key: str) -> None:
        if key != self.name_variant:
            with self.prevent(Input.Changed):
                self.display_name.value = ""
            self.name_variant = key

    def set_paths(self, paths: tuple[Path, ...]) -> None:
        """Set a folder or explicit file set without going through the text input."""
        if not self.active or self.path.disabled:
            return
        self.path_text = ""
        with self.prevent(Input.Changed):
            self.path.value = ""
        self.update_paths(paths)
        self.reload()

    def update_paths(self, paths: tuple[Path, ...]) -> None:
        if paths != self.paths:
            self.paths = paths
            self.invalidate(reset_source=True)
            self.bind_name("")

    def on_input_changed(self, event: Input.Changed) -> None:
        if not self.active or event.input.disabled or event.value != event.input.value:
            return
        if event.input is self.path and self.path.value != self.path_text:
            self.reload()
        elif event.input is self.display_name and self.result is not None:
            self.reads.stop()
            self.reviewed_input = None
            if self.debounce is not None:
                self.debounce.stop()
            self.present("Review the updated display name.", "Waiting to preview…")
            self.debounce = self.set_timer(DEBOUNCE_SECONDS, self.preview_modes)

    def on_input_submitted(self) -> None:
        # Enter flushes pending inspection; it never approves an import.
        if self.debounce is not None:
            if self.result is None:
                self.inspect_paths()
            else:
                self.preview_modes()

    def on_select_changed(self, event: Select.Changed) -> None:
        if (
            event.select is self.choice
            and self.choice.display
            and self.active
            and self.result is not None
            and not self.path.disabled
            and event.value == self.choice.value
        ):
            if self.selected:
                self.variant_lost = False
            self.preview_modes()

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        attempt = self.commands.unanswered.get(self.intent)
        if isinstance(attempt, ImportSubmission):
            self.show_admission(attempt)
        elif self.receipt:
            self.poll_job(manual=manual)
        elif (
            manual
            and (recovery := self.commands.recovery)
            and (saved := self.saved_attempt or self.absent_attempt)
        ):
            self.check_saved(recovery, saved)
        elif not self.journal_checked and (recovery := self.commands.recovery):
            self.lock_draft()
            if self.saved_attempt:
                self.show_saved()
                return
            self.present("Checking for an unanswered import.", "Checking submissions…")
            self.reads.start(
                lambda: recovery.find(self.intent), self.receive_attempt, manual=manual
            )
        else:
            self.reads.stop()
            self.invalidate()
            if self.models.store != self.snapshot.store:
                self.present("Store changed. Return and refresh.", "Import unavailable", "failed")
                return
            # Reconcile text edits that arrived while this screen was covered.
            if self.path.value or self.path_text:
                self.path_text = self.path.value
                try:
                    paths = _paths(self.path_text) if self.path_text.strip() else ()
                except Problem as error:
                    self.update_paths(())
                    self.present(explain(error), "Check the paths", "warning")
                    return
                self.update_paths(paths)
            if self.paths:
                self.present("Read metadata and check required pins.", "Waiting to inspect…")
                self.debounce = self.set_timer(DEBOUNCE_SECONDS, self.inspect_paths)
            else:
                self.present("Enter a folder or model files to inspect.", "Nothing submitted")

    def receive_attempt(self, result: Attempt | Problem | None) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.present(explain(result), "Cannot check submissions", "warning")
        elif result:
            self.saved_attempt = result
            self.show_saved()
        else:
            self.journal_checked = True
            self.path.disabled = self.choice.disabled = self.display_name.disabled = False
            self.set_focus(self.path)
            self.reload()

    def lock_draft(self) -> None:
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.invalidate()

    def check_saved(self, recovery: Recovery, saved: Attempt) -> None:
        self.saved_attempt = saved
        self.journal_checked = False
        self.lock_draft()
        self.present(submission_identity(saved.store, saved.submission_id), "Checking submission…")
        self.reads.start(lambda: recovery.check(saved), self.show_saved)

    def show_saved(self, result: RecoveryResult | Problem | None = None) -> None:
        if not self.active or (saved := self.saved_attempt) is None:
            return
        if isinstance(result, RecoveryResult):
            if result.state == RecoveryState.STALE:
                self.saved_attempt = self.absent_attempt = None
                self.journal_checked = False
                self.reload()
                return
            if result.state == RecoveryState.ABSENT:
                self.absent_attempt = saved
                self.saved_attempt = None
                self.receive_attempt(None)
                return
            if result.receipt:
                self.receipt_attempt = saved
                self.show_receipt(result.job.review if result.job else None, result.receipt)
                return
        status = result.state if isinstance(result, RecoveryResult) else "Submission unanswered"
        detail = explain(result) if isinstance(result, Problem) else "Check before importing again."
        self.present(
            submission_identity(saved.store, saved.submission_id) + f"\n{detail}",
            status,
            "warning",
            actions=("check",),
        )

    def invalidate(self, *, reset_source: bool = False) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        self.previews = ()
        self.reviewed.clear()
        self.reviewed_input = None
        self.result = None
        if reset_source:
            self.keys = ()
            self.variant_lost = False
            with self.prevent(Select.Changed):
                self.choice.clear()
            self.choice.display = False
            self.display_name.display = False
            self.viewport.scroll_to(y=0, animate=False)

    def inspect_paths(self) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        if not self.active or self.path_text != self.path.value or self.path.disabled:
            return
        paths = self.paths
        self.present("Reading metadata and checking required pins.", "Inspecting model files…")
        self.reads.start(
            lambda: _discover(self.models, paths),
            lambda result: self.receive(result) if paths == self.paths else None,
        )

    def show_discovery(self, result: Discovery) -> None:
        selected = self.selected
        keys = tuple(selection_key(variant) for variant in result.scan.variants)
        if len(keys) != len(set(keys)):
            self.invalidate()
            self.choice.display = self.display_name.display = False
            self.present("Select a narrower model source.", "Ambiguous variants", "warning")
            return
        if selected and selected not in keys:
            self.variant_lost = True
        if self.name_variant not in keys:
            self.bind_name("")
        if keys != self.keys:
            with self.prevent(Select.Changed):
                self.choice.set_options(
                    (Text(plain(f"{name.variant.name} / {variant.files[0].name}")), key)
                    for name, variant, key in zip(
                        result.names, result.scan.variants, keys, strict=True
                    )
                )
                if selected in keys:
                    self.choice.value = selected
                elif len(keys) == 1 and not self.keys and not self.variant_lost:
                    self.choice.value = keys[0]
        self.keys = keys
        self.result = result
        self.choice.display = len(keys) > 1 or (bool(keys) and not self.selected)
        self.preview_modes()

    def preview_modes(self) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        result = self.result
        if (
            not self.active
            or self.path.disabled
            or result is None
            or self.path_text != self.path.value
        ):
            return
        self.reads.stop()
        self.previews = ()
        self.reviewed.clear()
        self.reviewed_input = None
        if key := self.selected:
            self.bind_name(key)
        paths, key, name = inputs = self.review_input()
        self.display_name.display = bool(key)
        if not key:
            count = len(self.keys)
            lines = [f"{count} complete model variants"]
            if self.variant_lost:
                lines.insert(0, "Selected variant is no longer available. Choose a replacement.")
            lines.extend(f"Excluded: {plain(reason)}" for reason in result.scan.blockers)
            self.present(
                "\n".join(lines),
                "Choose a variant" if count else "No complete model variant",
                "warning",
            )
            return
        suggested = result.display_name((self.keys.index(key),))
        self.display_name.placeholder = suggested
        try:
            label = display_name(name) if name else suggested
        except Problem as error:
            self.present(explain(error), "Check the display name", "warning")
            return
        self.present(plain(f"Model: {label}"), "Checking transfer modes…")

        def read() -> tuple[Review | Problem, ...]:
            previews: list[Review | Problem] = []
            for action in TRANSFER_ACTIONS:
                try:
                    request = import_request(
                        paths, action.command, selected=key, name=name, offline=self.offline
                    )
                    review = self.commands.operations.preview(request, self.snapshot)
                    if (
                        review.store,
                        review.operation,
                        review.target,
                        dict(review.facts).get("mode"),
                    ) != (self.snapshot.store, IMPORT, request.target, action.command):
                        raise Problem(Reason.CHANGED, "Import preview scope changed")
                    previews.append(review)
                except Problem as error:
                    previews.append(error)
                except OSError:
                    previews.append(Problem(Reason.UNAVAILABLE, "Cannot preview transfer"))
            return tuple(previews)

        def apply(previews: tuple[Review | Problem, ...] | Problem) -> None:
            if (
                not self.active
                or inputs != self.review_input()
                or self.path_text != self.path.value
            ):
                return
            if isinstance(previews, Problem):
                self.present(explain(previews), "Import unavailable", "failed")
                return
            self.previews = previews
            self.reviewed_input = inputs
            self.show_previews()

        self.reads.start(read, apply)

    def show_previews(self) -> None:
        result = self.result
        if result is None or self.reviewed_input != self.review_input() or not self.previews:
            return
        index = self.keys.index(self.selected)
        variant = result.scan.variants[index]
        name = self.display_name.value
        label = display_name(name) if name else result.display_name((index,))
        quantization = ", ".join(variant.quantization) or "unknown quantization"
        architecture = variant.architecture or "unknown architecture"
        unit = "shard" if variant.format == "gguf" else "file"
        unit += "s" if len(variant.files) != 1 else ""
        heading = plain(
            f"Model: {label} / {architecture} / {quantization} / {len(variant.files)} {unit}"
        )
        source = plain(f"Source: {variant.files[0].name}")
        self.reviewed.clear()
        selected_mode = next(
            action.label for action in TRANSFER_ACTIONS if action.command == self.mode
        )
        effects: list[str] = []
        destinations: dict[str, list[str]] = {}
        details: dict[tuple[str, ...], list[str]] = {}
        for action, review in zip(TRANSFER_ACTIONS, self.previews, strict=True):
            try:
                if isinstance(review, Problem):
                    raise review
                destination = dict(review.facts).get("destination")
                if isinstance(destination, str):
                    destinations.setdefault(destination, []).append(action.label)
                review.require(self.snapshot.store, review.digest)
                effects.append(_effects(action.command, review))
                lines = tuple(
                    _mapping(step)
                    for kind in (REGISTER, TRANSFER)
                    for step in review.steps
                    if step.kind == kind
                )
                details.setdefault(lines, []).append(action.label)
                self.reviewed[action.command] = review
            except Problem as error:
                effects.append(f"{action.label} unavailable: {explain(error)}")
        targets = [
            plain(
                f"Destination: {path}"
                if len(destinations) == 1
                else f"Destination ({', '.join(modes)}): {path}"
            )
            for path, modes in destinations.items()
        ]
        mappings = []
        for lines, modes in details.items():
            if len(details) > 1:
                mappings.append(f"Effects for {', '.join(modes)}:")
            mappings.extend(lines)
        if not mappings:
            mappings = ["Original paths:", *(plain(file.path) for file in variant.files)]
        transfer = f"Transfer: {selected_mode}"
        actions = tuple(self.reviewed)
        selected_review = self.reviewed.get(self.mode)
        changed = bool(
            selected_review
            and self.absent_attempt
            and selected_review.digest != self.absent_attempt.digest
        )
        if selected_review and not changed:
            actions += ("approve",)
        elif selected_review is None:
            transfer += " (unavailable)"
        exclusions = [f"Excluded: {plain(reason)}" for reason in result.scan.blockers]
        if changed:
            status = "Import review changed"
            exclusions.insert(0, "Dismiss the absent attempt in Jobs, then refresh here.")
        elif "approve" in actions:
            status = "Review import"
        elif self.reviewed:
            status = "Choose a transfer mode"
        else:
            status = "No transfer mode available"
        self.present(
            "\n".join((heading, transfer, source, *targets, *effects, *mappings, *exclusions)),
            status,
            "normal" if "approve" in actions else "warning",
            actions=actions,
        )

    def restore(self, result: Result | None) -> None:
        # More can select a method but cannot approve an import.
        if self.path.value != self.path_text or (result and result.action.id == f"{VIEW}.approve"):
            result = None
        super().restore(result)

    @property
    def exit_warning(self) -> str:
        if self.path.value and not self.receipt:
            return "The model import draft will be lost."
        return ""

    def dispatch(self, item: Action) -> None:
        if not self.active or item.availability(self.context) is not True:
            return
        if item.context == "import mode" or item.id == f"{VIEW}.approve":
            if (
                self.bar.layout_result.blocked
                or self.path.value != self.path_text
                or self.review_input() != self.reviewed_input
                or self.receipt
                or self.path.disabled
                or self.intent in self.commands.unanswered
            ):
                return
            if item.context == "import mode":
                self.mode = item.command
                self.viewport.scroll_to(y=0, animate=False)
                self.show_previews()
            elif review := self.reviewed.get(self.mode):
                self.reads.stop()
                absent = self.absent_attempt
                if absent and absent.digest != review.digest:
                    return
                submission = (
                    ImportSubmission(review, id=absent.submission_id, sending=True, durable=absent)
                    if absent
                    else ImportSubmission(review, sending=True)
                )
                self.commands.unanswered[self.intent] = submission
                self.show_unknown(submission)
                self.app.run_worker(self.submit(submission), group="admissions")
        elif item.destination == "job" and (receipt := self.receipt) and receipt.detail_id:
            self.poll_job(open_detail=True)
        elif item.command == "check":
            if self.saved_attempt and (recovery := self.commands.recovery):
                self.check_saved(recovery, self.saved_attempt)
                return
            attempt = self.commands.unanswered.get(self.intent)
            if attempt and not attempt.sending and not self.reads.worker:
                self.reads.start(
                    lambda: self.commands.check_submission(attempt),
                    lambda result: self.checked(attempt, result),
                )
        else:
            if item.command == "back" and self.receipt:
                acknowledge(self.app, self.commands.recovery, self.receipt_attempt)
            super().dispatch(item)

    async def submit(self, attempt: ImportSubmission) -> None:
        try:
            result: Receipt | Review | Problem = await asyncio.to_thread(
                self.commands.submit, self.intent, attempt
            )
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        attempt.outcome = result
        screen = self.app.screen
        if isinstance(screen, ImportModel) and screen.intent == self.intent:
            screen.show_admission(attempt)

    def show_admission(self, attempt: ImportSubmission) -> None:
        if not self.active or self.commands.unanswered.get(self.intent) is not attempt:
            return
        result, attempt.outcome = attempt.outcome, None
        if result is None:
            self.show_unknown(attempt)
        elif isinstance(result, Review) or (
            isinstance(result, Problem) and result.reason in REFUSALS
        ):
            del self.commands.unanswered[self.intent]
            self.path.disabled = self.choice.disabled = self.display_name.disabled = False
            self.absent_attempt = None
            self.journal_checked = self.commands.recovery is None
            self.invalidate()
            detail = (
                explain(result) if isinstance(result, Problem) else "The import preview changed."
            )
            self.present(
                f"{detail}\nRefresh or edit the paths to inspect again.", "Not admitted", "warning"
            )
        else:
            self.checked(attempt, result)

    def show_unknown(self, attempt: Submission, error: str = "") -> None:
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        facts = dict(attempt.review.facts)
        self.present(
            submission_identity(attempt.review.store, attempt.id)
            + "\n"
            + plain(f"{facts.get('mode')}: {facts.get('destination')}")
            + (f"\n{error}" if error else "")
            + "\nWork may be active. Check before retrying.",
            "Submitting…" if attempt.sending else "Submission unknown",
            "warning",
            actions=() if attempt.sending else ("check",),
        )

    def checked(self, attempt: Submission, result: Receipt | Problem | None) -> None:
        if not self.active or self.commands.unanswered.get(self.intent) is not attempt:
            return
        if isinstance(result, StaleSubmission):
            del self.commands.unanswered[self.intent]
            self.absent_attempt = None
            self.journal_checked = False
            self.reload()
        elif isinstance(result, Problem):
            self.show_unknown(attempt, explain(result))
        elif result is None:
            del self.commands.unanswered[self.intent]
            self.absent_attempt = attempt.durable
            self.receive_attempt(None)
        elif not attempt.matches(result):
            self.show_unknown(attempt, "Receipt identity changed")
        else:
            del self.commands.unanswered[self.intent]
            self.receipt_attempt = attempt.durable
            self.show_receipt(attempt.review, result)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        self.receipt = receipt
        self.path.disabled = self.choice.disabled = self.display_name.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        self.set_focus(self.bar.buttons[0], scroll_visible=False)
        if receipt.history_cleared:
            self.show_cleared(receipt)
            return
        destination = dict(review.facts).get("destination") if review else None
        self.present(
            receipt_text(receipt) + (f"\nDestination: {plain(destination)}" if destination else ""),
            "Admitted",
            "active",
        )
        self.job_poll = self.set_interval(POLL_SECONDS, self.poll_job)
        self.poll_job()

    def poll_job(self, *, manual: bool = False, open_detail: bool = False) -> None:
        if (
            not self.active
            or self.receipt is None
            or not self.receipt.detail_id
            or (self.terminal and not (manual or open_detail))
            or (self.reads.worker and not open_detail)
        ):
            return
        receipt = self.receipt
        focus = self.focused

        def apply(result: Job | Receipt | Problem) -> None:
            if not self.active or self.receipt != receipt:
                return
            self.show_job(result)
            if open_detail and isinstance(result, Job):
                open_receipted_job(self, self.commands, receipt, focus)

        self.reads.start(lambda: self.commands.receipt_job(receipt), apply, manual=manual)

    def show_cleared(self, receipt: Receipt) -> None:
        self.receipt = receipt
        self.stop_polling()
        self.present(
            f"{receipt_text(receipt)}\n{plain(receipt.disposition)}",
            "History cleared",
        )

    def show_job(self, result: Job | Receipt | Problem) -> None:
        if not self.active or self.receipt is None:
            return
        if isinstance(result, Receipt):
            self.show_cleared(result)
            return
        identity = receipt_text(self.receipt)
        if isinstance(result, Problem):
            self.present(
                f"{identity}\n{explain(result)}",
                "Job progress unavailable",
                "warning",
            )
            return
        facts = dict(result.review.facts)
        lines = [
            identity,
            plain(f"Transfer: {facts.get('mode')} / {facts.get('destination')}"),
            STATUS[result.state],
        ]
        steps = tuple(zip(result.review.steps, result.progress, strict=False))
        finished = sum(progress.state == "succeeded" for _, progress in steps)
        lines.append(f"Steps: {finished} / {len(result.review.steps)} succeeded")
        for step, progress in steps:
            if progress.state not in ("succeeded", "pending"):
                lines.append(f"{plain(Path(step.target).name)}: {progress_label(progress)}")
        self.present("\n".join(lines), STATUS[result.state], actions=("job",))
        if result.state.terminal:
            self.stop_polling()

    def stop_polling(self) -> None:
        self.terminal = True
        if self.job_poll:
            self.job_poll.stop()
