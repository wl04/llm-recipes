"""Inspect a local source or a pinned public manifest before requesting any work."""

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, SelectionList, Static

from llm_recipes.application.contracts import Request, Snapshot
from llm_recipes.application.models import Scan, Variant
from llm_recipes.application.models.local import observed, selection_key
from llm_recipes.application.models.naming import CandidateName, reported_text
from llm_recipes.application.models.naming import Discovery as LocalDiscovery
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.models.selection import Selection, inventory


@dataclass(frozen=True)
class Candidates:
    local: LocalDiscovery
    keys: tuple[str, ...]


type Discovery = Candidates | tuple[PinnedFile, ...]


def _label(variant: Variant, name: CandidateName) -> Text:
    details = name.variant.name
    if name.variant.preparer:
        details += f" / Reported preparer: {name.variant.preparer}"
    size = sum(file.size for file in variant.files)
    return Text(
        plain(
            f"{variant.files[0].name} / {details} / {variant.format} / "
            f"{variant.architecture or 'unknown'} / {size} B"
        )
    )


def _inspect(models: Models, path: Path, remote: bool) -> Discovery:
    if not str(path).isprintable() or not path.is_absolute():
        raise Problem(Reason.INVALID, "Enter an absolute local path")
    if remote:
        return models.manifest(path)
    local = models.discover_non_gguf(path)
    scan = local.scan
    if scan.source != str(path):
        raise Problem(Reason.CHANGED, "Source changed. Inspect again.")
    keys = tuple(selection_key(v) for v in scan.variants)
    if len(keys) != len(set(keys)):
        raise Problem(Reason.INVALID, "Ambiguous variants. Select a narrower source.")
    return Candidates(local, keys)


class Discover(Inspection[Discovery]):
    BINDINGS = bindings("discover")
    AUTO_FOCUS = "Input"
    DEFAULT_CSS = """
    Discover .discovery {
        width: 100%; max-width: 120; height: 100%; padding: 0 1; background: $panel;
    }
    Discover SelectionList { height: 1fr; background: $surface; }
    Discover SelectionList:focus > .option-list--option-highlighted { text-style: bold reverse; }
    Discover #model-naming { height: 3; }
    Discover #model-naming Static { width: 14; height: 3; content-align: left middle; }
    Discover #model-display-name { width: 1fr; }
    Discover VerticalScroll { height: 2fr; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        models: Models,
        snapshot: Snapshot,
        *,
        remote: bool = False,
    ) -> None:
        self.source = ""
        self.models = models
        self.remote = remote
        super().__init__("discover", reads, snapshot.offline, self.query_source(), self.show_source)
        self.commands = commands
        self.snapshot = snapshot
        self.path = Input(placeholder="Absolute path", id="discovery-path")
        self.variants = SelectionList[str](compact=True)
        self.variants.display = False
        self.name_field = Input(placeholder="Display name", id="model-display-name")
        self.naming = Horizontal(Static("Display name"), self.name_field, id="model-naming")
        self.naming.display = False
        self.suggestion = ""
        self.discovery: Discovery | None = None
        self.changed = False
        self.viewport = VerticalScroll(self.body)

    def compose(self) -> ComposeResult:
        with Vertical(classes="discovery"):
            yield Static("Download model" if self.remote else "Add existing model", classes="title")
            yield Static(
                "Local manifest for public HTTPS files / Enter: inspect metadata only"
                if self.remote
                else "Non-GGUF file, directory or cache snapshot / GGUF: use Import GGUF"
            )
            yield self.path
            yield self.variants
            yield self.naming
            yield self.viewport
            yield self.bar

    def on_input_changed(self, event: Input.Changed) -> None:
        if not self.active:
            return
        if event.input is self.path and self.path.value != self.source:
            self.reads.stop()
            self.source = ""
            self.reset_source()
            self.instructions()
        elif (
            event.input is self.name_field
            and self.naming.display
            and "scan" in self.context.actions
        ):
            self.show_selection()

    def on_input_submitted(self) -> None:
        if self.path.has_focus:
            self.dispatch(lookup("discover.scan"))

    def reset_source(self) -> None:
        self.discovery = None
        self.variants.clear_options()
        self.variants.display = False
        self.naming.display = False
        self.name_field.value = ""
        self.suggestion = ""
        self.changed = False
        self.viewport.scroll_to(y=0, animate=False)

    def instructions(self) -> None:
        text = (
            "Choose a trusted JSON manifest with size and SHA-256 for each file.\n"
            "Public HTTPS only. No credentials or gated sources. Inspection never downloads.\n"
            "Runtime and GPU fit may be unknown until acquisition."
            if self.remote
            else "Register in place: read-only, no copy. Keep the source available.\n"
            "Copy into managed storage: needs space for files not already cached.\n"
            "Neither option takes ownership of your originals."
        )
        self.present(text, "Enter a path and inspect it", actions=("scan",))

    def query_source(self) -> partial[Discovery]:
        return partial(_inspect, self.models, Path(self.source), self.remote)

    def reload(self, *, manual: bool = False) -> None:
        if self.pending or not self.active:
            return
        if self.models.store != self.snapshot.store:
            self.present("Store changed. Return and refresh.", "Inspection unavailable", "failed")
            return
        if not self.source or self.source != self.path.value:
            self.instructions()
            return
        self.query_result = self.query_source()
        self.present("Inspecting source…", "No work submitted")
        super().reload(manual=manual)

    def receive(self, result: Discovery | Problem) -> None:
        if not self.active or self.source != self.path.value:
            return
        if isinstance(result, Problem):
            self.reset_source()
            self.present(
                explain(result), "Check the source and inspect again", "failed", actions=("scan",)
            )
            return
        self.show_source(result)

    def show_source(self, result: Discovery) -> None:
        previous = self.discovery
        self.discovery = result
        if not isinstance(result, Candidates):
            total = sum(f.size for f in result)
            actions: tuple[str, ...] = ("scan", "download")
            if len(result) == 1 and result[0].name.endswith(".gguf"):
                actions += ("pin",)
            self.present(
                f"{len(result)} pinned files / up to {total} B in managed storage\n"
                "Public HTTPS only. Reuse preserves ownership. Fit unknown until acquisition.\n"
                + inventory(result),
                "Metadata only / review the entire manifest before download",
                actions=actions,
            )
            if previous is None:
                self.set_focus(self.viewport)
            return
        keys = result.keys
        old = previous.keys if isinstance(previous, Candidates) else ()
        if old != keys:
            selected = set(self.variants.selected)
            self.changed = not selected.issubset(keys)
            if self.changed:
                selected.clear()
            index = self.variants.highlighted
            cursor = old[index] if index is not None else None
            self.variants.clear_options()
            self.variants.add_options(
                (_label(v, name), key, key in selected)
                for key, v, name in zip(
                    keys, result.local.scan.variants, result.local.names, strict=True
                )
            )
            self.variants.display = bool(keys)
            if keys:
                self.variants.highlighted = keys.index(cursor) if cursor in keys else 0
                if not old:
                    self.set_focus(self.variants)
        self.show_selection()

    def on_selection_list_selected_changed(self) -> None:
        if self.active and self.variants.display and "scan" in self.context.actions:
            self.show_selection()

    def show_selection(self) -> None:
        result = self.discovery
        if not isinstance(result, Candidates):
            return
        scan = result.local.scan
        selected = set(self.variants.selected)
        self.naming.display = bool(result.keys)
        if self.name_field.value == self.suggestion:
            indices = tuple(i for i, key in enumerate(result.keys) if key in selected)
            self.suggestion = result.local.display_name(indices)
            self.name_field.value = self.suggestion
        count = len(scan.variants)
        lines = [f"{count} complete variants / {scan.duplicate_bytes} B duplicate data"]
        lines.extend(f"Excluded: {plain(reason)}" for reason in scan.blockers)
        actions: tuple[str, ...] = ("scan",)
        if selected:
            self.changed = False
            variants = tuple(
                v for k, v in zip(result.keys, scan.variants, strict=True) if k in selected
            )
            files = observed(Scan(scan.source, variants, 0))
            total = sum(file.size for file in files)
            unit = "file" if len(files) == 1 else "files"
            lines.append(f"Selected: {len(files)} {unit} / {total} B / copy needs up to {total} B")
            if reported_text(self.name_field.value):
                actions += ("reference", "copy")
            else:
                lines.append("Enter a valid display name before reviewing registration.")
        else:
            files = ()
        lines.extend(
            (
                "Reference: external, read-only, 0 B copied. Copy: reuse verified files.",
                "No adoption or overwrite. Compare runtime and GPU fit in New profile.",
                inventory(files),
            )
        )
        message = f"{len(selected)} selected / Space: toggle / {count - len(selected)} excluded"
        if self.changed:
            message = "Selection changed / check variants again"
        elif scan.blockers:
            message = f"{len(selected)} selected / {plain(scan.blockers[0])}"
        tone = "warning" if self.changed or scan.blockers else "normal"
        self.present("\n".join(lines), message, tone, actions=actions)

    async def save_pin(self, path: Path, files: tuple[PinnedFile, ...]) -> None:
        try:
            key = await asyncio.to_thread(self.models.pin_projector, path, expected=files)
        except Problem as error:
            self.reset_source()
            self.present(explain(error), "Inspect the manifest again", "failed", actions=("scan",))
        else:
            self.present(
                f"Projector pin saved: {key}\nNo download. Select it with F7 in Profiles.\n"
                + inventory(files),
                "Metadata only / Prepare reviews any download",
                actions=("scan", "download"),
            )
        finally:
            self.pending = False
            self.path.disabled = False

    def dispatch(self, item: Action) -> None:
        if self.pending:
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if not self.active or not item.availability(self.context):
            return
        if item.id == "discover.scan":
            self.source = self.path.value
            self.reload(manual=True)
            return
        result = self.discovery
        if not result or self.source != self.path.value:
            return
        if isinstance(result, Candidates):
            name = reported_text(self.name_field.value)
            if not self.variants.selected or name is None:
                return
            selection = Selection.local(
                result.local.scan,
                self.variants.selected,
                copy=item.id == "discover.copy",
                name=name,
            )
        else:
            if item.id == "discover.pin":
                self.reads.stop()
                self.pending = True
                self.path.disabled = True
                self.present("Saving projector metadata…", "No download")
                self.app.run_worker(self.save_pin(Path(self.source), result), group="projector-pin")
                return
            selection = Selection(Request("models.acquire", str(Path(self.source))), result)
        request = selection.request
        review = ReviewScreen(
            self.reads,
            self.commands,
            Target(self.snapshot.store, request.target, self.snapshot.revision),
            self.offline,
            lambda: self.commands.operations.preview(request, self.snapshot),
            operation=request.operation,
            subject=selection.subject,
            guard=selection.guard,
        )
        open_review(self, review)
