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
from llm_recipes.application.models.importing import IMPORT, REGISTER, TRANSFER, import_request
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.naming import Discovery
from llm_recipes.application.models.registration import Models
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action, owned
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.submission import Intent, Submission
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, progress_label

VIEW = "import_gguf"
TRANSFER_ACTIONS = tuple(item for item in owned(VIEW) if item.context == "import mode")
DEBOUNCE_SECONDS = 0.25
POLL_SECONDS = 0.5
REFUSALS = (Reason.BLOCKED, Reason.INVALID, Reason.DENIED, Reason.CHANGED, Reason.UNSUPPORTED)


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
        "copy": f"Copy: {size} B; originals stay.",
        "symlink": f"Symlink: {size} B copied; originals must stay available.",
        "hard-link": f"Hard link: {size} B copied; both paths share the same file.",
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


class ImportGGUF(Inspection[Discovery]):
    BINDINGS = bindings(VIEW)
    AUTO_FOCUS = "#import-gguf-paths"
    DEFAULT_CSS = """
    ImportGGUF .import-form {
        width: 100%; max-width: 120; height: 100%; padding: 0 1; background: $panel;
    }
    ImportGGUF .import-hint { height: auto; }
    ImportGGUF VerticalScroll { height: 1fr; }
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
        self.viewport = VerticalScroll(self.body)
        self.debounce: Timer | None = None
        self.job_poll: Timer | None = None
        # Do not allow a new draft to bypass an unanswered submission on this store.
        self.intent: Intent = (snapshot.store, IMPORT, VIEW)
        self.receipt: Receipt | None = None
        self.terminal = False
        self.result: Discovery | None = None
        self.source = ""
        self.paths: tuple[Path, ...] = ()
        self.keys: tuple[str, ...] = ()
        self.reviewed: dict[str, Review] = {}
        self.reviewed_key = ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="import-form"):
            yield Static("Import Model", classes="title")
            yield Static(
                "Enter one model folder or all files in a set. Quote paths with spaces.",
                classes="import-hint",
            )
            yield self.path
            yield self.choice
            yield self.viewport
            yield self.bar

    def discover(self) -> Discovery:
        return _discover(self.models, self.paths)

    @property
    def selected(self) -> str:
        if len(self.keys) == 1:
            return self.keys[0]
        selected = self.choice.value
        return selected if isinstance(selected, str) and selected in self.keys else ""

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input is self.path and self.active and self.path.value != self.source:
            self.reload()

    def on_input_submitted(self) -> None:
        # Enter flushes a pending inspection and cannot select a transfer mode.
        if self.debounce is not None:
            self.inspect_paths()

    def on_select_changed(self, event: Select.Changed) -> None:
        if (
            event.select is self.choice
            and self.choice.display
            and self.active
            and self.result is not None
            and not self.path.disabled
        ):
            self.preview_modes()

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        attempt = self.commands.unanswered.get(self.intent)
        if isinstance(attempt, ImportSubmission):
            self.show_admission(attempt)
        elif self.receipt:
            self.poll_job(manual=manual)
        else:
            self.reads.stop()
            self.invalidate(reset_source=self.source != self.path.value)
            self.source = self.path.value
            if self.models.store != self.snapshot.store:
                self.present("Store changed. Return and refresh.", "Import unavailable", "failed")
            elif self.source.strip():
                self.present("Read metadata and check required pins.", "Waiting to inspect…")
                self.debounce = self.set_timer(DEBOUNCE_SECONDS, self.inspect_paths)
            else:
                self.present("Enter a folder or model files to inspect.", "Nothing submitted")

    def invalidate(self, *, reset_source: bool = False) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        self.reviewed.clear()
        self.reviewed_key = ""
        self.result = None
        if reset_source:
            self.keys = ()
            self.choice.display = False
            self.viewport.scroll_to(y=0, animate=False)

    def inspect_paths(self) -> None:
        if self.debounce is not None:
            self.debounce.stop()
            self.debounce = None
        if not self.active or self.source != self.path.value or self.path.disabled:
            return
        try:
            self.paths = _paths(self.source)
        except Problem as error:
            self.present(explain(error), "Check the paths", "warning")
            return
        source = self.source
        paths = self.paths
        self.present("Reading metadata and checking required pins.", "Inspecting model files…")
        self.reads.start(
            lambda: _discover(self.models, paths),
            lambda result: self.receive(result) if source == self.path.value else None,
        )

    def show_discovery(self, result: Discovery) -> None:
        selected = self.selected
        keys = tuple(selection_key(variant) for variant in result.scan.variants)
        if len(keys) != len(set(keys)):
            self.invalidate(reset_source=True)
            self.present("Select a narrower model source.", "Ambiguous variants", "warning")
            return
        if len(keys) > 1 and keys != self.keys:
            self.choice.set_options(
                (Text(plain(f"{name.variant.name} / {variant.files[0].name}")), key)
                for name, variant, key in zip(result.names, result.scan.variants, keys, strict=True)
            )
            if selected in keys:
                self.choice.value = selected
        self.keys = keys
        self.result = result
        self.choice.display = len(keys) > 1
        self.preview_modes()

    def preview_modes(self) -> None:
        result = self.result
        if result is None or self.source != self.path.value:
            return
        self.reads.stop()
        self.reviewed.clear()
        key = self.selected
        exclusions = [f"Excluded: {plain(reason)}" for reason in result.scan.blockers]
        if not key:
            count = len(self.keys)
            self.present(
                "\n".join([f"{count} complete model variants", *exclusions]),
                "Choose a variant" if count else "No complete model variant",
                "warning",
            )
            return
        index = self.keys.index(key)
        name = result.display_name((index,))
        variant = result.scan.variants[index]
        files = variant.files
        quantization = ", ".join(variant.quantization) or "unknown quantization"
        architecture = variant.architecture or "unknown architecture"
        unit = "shard" if variant.format == "gguf" else "file"
        unit += "s" if len(files) != 1 else ""
        heading = plain(f"Model: {name} / {architecture} / {quantization} / {len(files)} {unit}")
        self.present(heading, "Checking transfer modes…")
        paths, source = self.paths, self.source

        def read() -> tuple[Review | Problem, ...]:
            previews: list[Review | Problem] = []
            for action in TRANSFER_ACTIONS:
                try:
                    request = import_request(
                        paths, action.command, selected=key, offline=self.offline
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
            if not self.active or source != self.path.value or key != self.selected:
                return
            if isinstance(previews, Problem):
                self.present(explain(previews), "Import unavailable", "failed")
                return
            self.show_previews(previews, heading, tuple(file.path for file in files), exclusions)

        self.reads.start(read, apply)

    def show_previews(
        self,
        previews: tuple[Review | Problem, ...],
        heading: str,
        sources: tuple[str, ...],
        exclusions: list[str],
    ) -> None:
        effects: list[str] = []
        destinations: dict[str, list[str]] = {}
        details: dict[tuple[str, ...], list[str]] = {}
        for action, review in zip(TRANSFER_ACTIONS, previews, strict=True):
            try:
                if isinstance(review, Problem):
                    raise review
                destination = dict(review.facts).get("destination")
                if isinstance(destination, str):
                    destinations.setdefault(destination, []).append(action.label)
                review.require(self.snapshot.store, review.digest)
                effects.append(_effects(action.command, review))
                lines = tuple(
                    _mapping(step) for step in review.steps if step.kind in (REGISTER, TRANSFER)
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
            mappings = ["Original paths:", *map(plain, sources)]
        self.reviewed_key = self.selected
        self.present(
            "\n".join((heading, *targets, *effects, *mappings, *exclusions)),
            "Choose a transfer mode" if self.reviewed else "No transfer mode available",
            "normal" if self.reviewed else "warning",
            actions=tuple(self.reviewed),
        )

    def restore(self, result: Result | None) -> None:
        # Only a transfer action on the inline preview can approve it.
        if result and result.action.context == "import mode":
            result = None
        super().restore(result)

    def dispatch(self, item: Action) -> None:
        if not self.active or item.availability(self.context) is not True:
            return
        if item.context == "import mode":
            if (
                self.bar.layout_result.blocked
                or self.path.value != self.source
                or self.selected != self.reviewed_key
                or self.receipt
                or self.path.disabled
                or self.intent in self.commands.unanswered
            ):
                return
            if review := self.reviewed.get(item.command):
                self.reads.stop()
                submission = ImportSubmission(review, sending=True)
                self.commands.unanswered[self.intent] = submission
                self.show_unknown(submission)
                self.app.run_worker(self.submit(submission), group="admissions")
        elif item.command == "check":
            attempt = self.commands.unanswered.get(self.intent)
            if attempt and not attempt.sending and not self.reads.worker:
                self.reads.start(
                    lambda: attempt.inspect(self.commands.operations),
                    lambda result: self.checked(attempt, result),
                )
        else:
            super().dispatch(item)

    async def submit(self, attempt: ImportSubmission) -> None:
        try:
            result: Receipt | Review | Problem = await asyncio.to_thread(
                self.commands.operations.approve, attempt.review, attempt.id
            )
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        attempt.outcome = result
        screen = self.app.screen
        if isinstance(screen, ImportGGUF) and screen.intent == self.intent:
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
            self.path.disabled = self.choice.disabled = False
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
        self.path.disabled = True
        self.choice.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        facts = dict(attempt.review.facts)
        self.present(
            plain(f"{facts.get('mode')}: {facts.get('destination')}")
            + f"\nSubmission: {attempt.id}"
            + (f"\n{error}" if error else "")
            + "\nWork may be active. Check before retrying.",
            "Submitting…" if attempt.sending else "Submission unknown",
            "warning",
            actions=() if attempt.sending else ("check",),
        )

    def checked(self, attempt: Submission, result: Receipt | Problem | None) -> None:
        if not self.active or self.commands.unanswered.get(self.intent) is not attempt:
            return
        if isinstance(result, Problem):
            self.show_unknown(attempt, explain(result))
        elif result is None:
            del self.commands.unanswered[self.intent]
            self.path.disabled = False
            self.choice.disabled = False
            self.reload()
        elif not attempt.matches(result):
            self.show_unknown(attempt, "Receipt identity changed")
        else:
            del self.commands.unanswered[self.intent]
            self.show_receipt(attempt.review, result)

    def show_receipt(self, review: Review, receipt: Receipt) -> None:
        self.receipt = receipt
        self.path.disabled = self.choice.disabled = True
        self.viewport.scroll_to(y=0, animate=False)
        if receipt.history_cleared:
            self.show_cleared(receipt)
            return
        destination = dict(review.facts).get("destination")
        self.present(
            plain(f"Job: {receipt.job_id} / {destination}")
            + "\nOpen Jobs to monitor or recover this import.",
            "Admitted",
            "active",
        )
        self.job_poll = self.set_interval(POLL_SECONDS, self.poll_job)
        self.poll_job()

    def poll_job(self, *, manual: bool = False) -> None:
        if (
            not self.active
            or self.receipt is None
            or not self.receipt.detail_id
            or (self.terminal and not manual)
            or self.reads.worker
        ):
            return
        receipt = self.receipt
        self.reads.start(lambda: self.inspect_job(receipt), self.show_job, manual=manual)

    def inspect_job(self, receipt: Receipt) -> Job | Receipt:
        try:
            return self.commands.inspect(Target(receipt.store, receipt.job_id, ""))
        except Problem as error:
            if error.reason != Reason.MISSING:
                raise
            try:
                recorded = self.commands.operations.inspect_submission(receipt.submission_id)
            except OSError:
                raise error from None
            if (
                recorded
                and recorded.history_cleared
                and (recorded.store, recorded.job_id, recorded.submission_id, recorded.digest)
                == (receipt.store, receipt.job_id, receipt.submission_id, receipt.digest)
            ):
                return recorded
            raise

    def show_cleared(self, receipt: Receipt) -> None:
        self.receipt = receipt
        self.stop_polling()
        self.present(
            plain(f"Job: {receipt.job_id}") + "\n" + plain(receipt.disposition),
            "History cleared",
        )

    def show_job(self, result: Job | Receipt | Problem) -> None:
        if not self.active or self.receipt is None:
            return
        if isinstance(result, Receipt):
            self.show_cleared(result)
            return
        job_id = self.receipt.job_id
        if isinstance(result, Problem) or result.review.digest != self.receipt.digest:
            detail = explain(result) if isinstance(result, Problem) else "Job identity changed"
            self.present(
                plain(f"Job: {job_id}") + f"\n{detail}\nOpen Jobs to inspect the import.",
                "Job progress unavailable",
                "warning",
            )
            return
        facts = dict(result.review.facts)
        lines = [
            plain(f"Job: {job_id} / {facts.get('mode')} / {facts.get('destination')}"),
            STATUS[result.state],
            "Open Jobs to inspect steps or recover this import.",
        ]
        steps = tuple(zip(result.review.steps, result.progress, strict=False))
        finished = sum(progress.state == "succeeded" for _, progress in steps)
        lines.append(f"Steps: {finished} / {len(result.review.steps)} succeeded")
        for step, progress in steps:
            if progress.state not in ("succeeded", "pending"):
                lines.append(f"{plain(Path(step.target).name)}: {progress_label(progress)}")
        self.present("\n".join(lines), STATUS[result.state])
        if result.state.terminal:
            self.stop_polling()

    def stop_polling(self) -> None:
        self.terminal = True
        if self.job_poll:
            self.job_poll.stop()
