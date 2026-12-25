"""An editable local draft. No registration or execution follows a save."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Input, Static

from llm_recipes.application.contracts import GPU, Row, Setting, Snapshot, Workspace
from llm_recipes.application.models.workspace import ImportedVariant
from llm_recipes.application.profiles import Draft, Profile
from llm_recipes.application.profiles.portable import Imported, parse_portable
from llm_recipes.application.profiles.ranking import compare
from llm_recipes.application.profiles.workspace import Evidence, ProfileWorkspace, Projection
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical
from llm_recipes.domain.settings import resolve
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import Decision, Dialog, Result
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.settings.editor import SettingsEditor
from llm_recipes.tui.workspaces.models.import_model import ImportChoice

from .presentation import estimate


@dataclass(frozen=True, slots=True)
class Choices:
    profile: Profile | None
    rows: dict[str, tuple[Row, ...]]
    fields: tuple[Setting, ...]
    roles: tuple[str, ...]
    warnings: tuple[str, ...]
    release: str


class Editor(Inspection[Choices]):
    BINDINGS = bindings("editor")
    AUTO_FOCUS = "#profile-name"
    DEFAULT_CSS = """
    Editor { background: $background; }
    Editor #draft-panels { height: 1fr; }
    Editor .draft-panel { padding: 1 2 0 2; background: $panel; }
    Editor #draft-identity { height: 8; margin-bottom: 1; }
    Editor #draft-effective { height: 1fr; }
    Editor.-wide #draft-panels { layout: horizontal; }
    Editor.-wide .draft-panel { width: 1fr; }
    Editor.-wide #draft-identity { height: 11; margin: 0 3 0 0; }
    Editor.-wide #draft-effective { height: 11; }
    Editor .caption { height: 1; color: $secondary; text-style: bold; }
    Editor Horizontal.entry { height: 1; }
    Editor.-roomy .caption { height: 2; }
    Editor .entry Static { width: 10; }
    Editor .entry Input { width: 1fr; }
    Editor .entry Input:focus {
        background: $primary; background-tint: transparent;
        color: $launcher-on-focus; text-style: bold;
    }
    Editor .entry Input:focus > .input--selection {
        background: $launcher-on-focus; color: $primary;
    }
    Editor #profile-estimate { height: auto; }
    Editor .selectors { height: 3; text-wrap: nowrap; text-overflow: ellipsis; }
    Editor.-roomy .selectors { height: 5; }
    """

    def __init__(
        self,
        reads: Reads,
        service: ProfileWorkspace,
        snapshot: Snapshot,
        *,
        target: Target | None = None,
        variant: str = "",
        imported: Imported | None = None,
        register: Callable[[str], Dialog] | None = None,
        pick_release: Callable[[str], ResourcePicker],
    ) -> None:
        super().__init__("editor", reads, snapshot.offline, self.load, self.populate)
        self.service = service
        self.snapshot = snapshot
        self.target = target
        self.imported = imported
        self.register = register
        self.pick_release = pick_release
        self.previous: Profile | None = None
        self.catalog: Choices | None = None
        self.cached: Evidence | None = None
        self.projection: Projection | None = None
        self.selected: dict[str, str] = {"model": variant} if variant else {}
        self.device = imported.hardware if imported else None
        self.overrides: Options = ()
        self.name_input = Input(id="profile-name", compact=True, max_length=128)
        self.port = Input(value="5190", id="profile-port", compact=True, max_length=5)
        self.served = Input(value="local-api", id="profile-served", compact=True, max_length=96)
        self.context_input = Input(id="profile-context", compact=True, max_length=9)
        self.controls = (self.name_input, self.served, self.port, self.context_input)
        for control in self.controls:
            control.disabled = True
        self.heading = ScreenHeading()
        self.panels = Vertical(id="draft-panels")
        self.evidence = VerticalScroll()
        self.return_scroll = 0.0
        self.body = Static(id="profile-estimate")
        self.resources = Static(classes="selectors")
        self.initial = ""
        self.confirming = ""
        self.saved: Profile | Problem | None = None
        self.picked: tuple[str, Target, GPU | None] | None = None
        self.reviewed: Draft | None = None
        self.import_return: tuple[ImportedVariant, str] | None = None
        self.registration_focus: Widget | None = None
        if imported:
            portable = parse_portable(imported.requirements.encode())
            self.name_input.value = portable.name
            self.served.value = portable.served_id
            self.port.value = str(portable.port)
            self.selected = dict(imported.matches)
            self.overrides = portable.settings

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Profiles")
        yield self.heading
        with self.panels:
            with Vertical(id="draft-identity", classes="draft-panel"):
                yield Static("Profile", classes="caption")
                with Horizontal(classes="entry"):
                    yield Static("Name")
                    yield self.name_input
                yield self.resources
                with Horizontal(classes="entry"):
                    yield Static("API ID")
                    yield self.served
                with Horizontal(classes="entry"):
                    yield Static("Port")
                    yield self.port
            with Vertical(id="draft-effective", classes="draft-panel"):
                yield Static("Effective configuration", classes="caption")
                with Horizontal(classes="entry"):
                    yield Static("Context")
                    yield self.context_input
                    yield Static("  tokens")
                with self.evidence:
                    yield self.body
        yield self.bar

    def on_resize(self) -> None:
        columns = self.size.width
        margin = frame_margin(columns)
        self.heading.align_below_strip(columns)
        self.panels.styles.margin = (2 if columns >= 120 else 1, margin, 1, margin)
        self.set_class(columns >= 120, "-wide")
        self.set_class(roomy_rows(self.size), "-roomy")
        if self.catalog:
            self.resources.update(Text(self.selection_text(self.catalog)))

    def load(self) -> Choices:
        if self.snapshot.store != self.service.materials.models.store:
            raise Problem(Reason.CHANGED, "Store changed")
        profile = self.service.profiles.get(self.target.key) if self.target else None
        if profile and self.target and str(profile.revision) != self.target.revision:
            raise Problem(Reason.CHANGED, "Profile revision changed. Reopen this editor.")
        release = self.selected.get("release", "")
        if profile and not self.initial:
            release = profile.draft.release
        warnings: list[str] = []
        rows = {}
        for key in ("model", "release", "device"):
            try:
                rows[key] = self.service.choices(key)
            except Problem as error:
                rows[key] = ()
                warnings.append(explain(error))
        if self.picked and self.picked[0] == "release":
            target = self.picked[1]
            try:
                if (
                    target.store != self.snapshot.store
                    or not any(row.key == target.key for row in rows["release"])
                    or self.service.materials.release(target.key).sha256 != target.revision
                ):
                    raise Problem(Reason.CHANGED, "Runtime changed. Choose again.")
                release = target.key
            except Problem as error:
                warnings.insert(0, explain(error))
        fields: tuple[Setting, ...] = ()
        roles: tuple[str, ...] = ()
        if release:
            try:
                fields = self.service.profiles.descriptors(release)
                adapter = self.service.adapter(self.service.materials.release(release))
                roles = tuple(role for role, _ in adapter.assets)
                if "projector" in roles:
                    rows["projector"] = self.service.choices("projector")
            except Problem as error:
                warnings.append(explain(error))
        return Choices(profile, rows, fields, roles, tuple(warnings), release)

    def show_heading(self) -> None:
        title = "Edit" if self.target else "Import" if self.imported else "New"
        target = f"{title} profile"
        if self.previous:
            target += f" · revision {self.previous.revision} / {self.profile_label}"
        self.heading.show_target(target, "Draft", detail="Save does not prepare or start")

    def reload(self, *, manual: bool = False) -> None:
        if self.saved and self.active:
            self.finish_save()
            return
        if self.pending or not self.active:
            return
        self.confirming = ""
        self.catalog = None
        if self.picked or self.import_return or manual:
            self.return_scroll = 0.0
        elif not self.return_scroll:
            self.return_scroll = self.evidence.scroll_y
        self.show_heading()
        self.resources.update("Reading available choices…")
        self.context_input.placeholder = "Checking runtime…"
        self.cached = None
        self.projection = None
        self.present("Checking selected references…", "Reading catalog…")
        super().reload(manual=manual)

    def receive(self, result: Choices | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.import_return = None
            self.picked = None
            self.return_scroll = 0.0
        super().receive(result)

    def populate(self, choices: Choices) -> None:
        picked, self.picked = self.picked, None
        if picked:
            key, target, device = picked
            if key == "release":
                if choices.release:
                    self.selected[key] = choices.release
            elif key == "device" and device and target.store == self.snapshot.store:
                # Bind the observed GPU, not a replacement using the same claim.
                self.selected[key] = target.key
                self.device = device
            elif (
                key != "device"
                and target.store == self.snapshot.store
                and any(
                    row.key == target.key and row.revision == target.revision
                    for row in choices.rows.get(key, choices.rows["model"])
                )
            ):
                self.selected[key] = target.key
            else:
                warning = f"{key.capitalize()} changed. Choose again."
                choices = replace(choices, warnings=(warning, *choices.warnings))
        returned, self.import_return = self.import_return, None
        if returned:
            imported, draft_fingerprint = returned
            if (
                draft_fingerprint == self.fingerprint()
                and imported.store == self.snapshot.store
                and any(
                    (row.key, row.revision) == (imported.variant.id, str(imported.variant.revision))
                    for row in choices.rows["model"]
                )
            ):
                self.selected["model"] = imported.variant.id
            else:
                choices = replace(
                    choices,
                    warnings=(
                        *choices.warnings,
                        "Imported variant or draft changed. Choose again.",
                    ),
                )
        self.catalog = choices
        if not self.initial:
            self.previous = choices.profile
            self.show_heading()
            if self.previous:
                draft = self.previous.draft
                self.name_input.value = draft.name
                self.port.value = str(draft.port)
                self.served.value = draft.served_id
                self.selected = {**dict(draft.references), "device": draft.device}
                self.device = self.previous.hardware
                self.overrides = draft.settings
            value = dict(self.overrides).get("context")
            if value is not None:
                self.context_input.value = str(value)
            self.initial = self.fingerprint()
            for control in self.controls:
                control.disabled = False
            self.set_focus(self.name_input, scroll_visible=False)
        self.context_input.placeholder = self.default_context()
        self.resources.update(Text(self.selection_text(choices)))
        self.recalculate()
        focus, self.registration_focus = self.registration_focus, None
        if focus and focus.is_mounted and focus.display and not focus.disabled:
            self.set_focus(focus, scroll_visible=False)

    def default_context(self) -> str:
        for setting in self.catalog.fields if self.catalog else ():
            if setting.key == "context":
                return f"Release default: {setting.default}"
        return "Select a runtime"

    def selection_text(self, choices: Choices) -> str:
        lines = []
        for role, key in (
            ("Model F2", "model"),
            ("Runtime F3", "release"),
            ("Device F4", "device"),
        ):
            selected = self.selected.get(key)
            row = next((r for r in choices.rows[key] if r.key == selected), None)
            label = row.label if row else "Unavailable" if selected else "Choose…"
            lines.append(
                plain(f"{role}: {label[:40]}" + (f" / {selected[:18]}" if selected else ""))
            )
        return ("\n\n" if roomy_rows(self.size) else "\n").join(lines)

    def fingerprint(self) -> str:
        return canonical(
            (
                [control.value for control in self.controls],
                self.selected,
                self.overrides,
                asdict(self.device) if self.device else None,
            )
        )

    def options(self) -> Options:
        values = dict(self.overrides)
        text = self.context_input.value
        if text:
            if not text.isascii() or not text.isdecimal():
                raise Problem(Reason.INVALID, "Context requires an integer token count")
            values["context"] = int(text)
        else:
            values.pop("context", None)
        return tuple(sorted(values.items()))

    def draft(self) -> Draft:
        if not self.port.value.isascii() or not self.port.value.isdecimal():
            raise Problem(Reason.INVALID, "Use a port between 1 and 65535")
        missing = [k for k in ("model", "release", "device") if not self.selected.get(k)]
        if missing:
            raise Problem(Reason.MISSING, "Choose " + ", ".join(missing))
        return Draft(
            self.name_input.value,
            self.selected["model"],
            self.selected["release"],
            self.selected["device"],
            int(self.port.value),
            self.served.value,
            self.options(),
            tuple(
                sorted(
                    (k, v)
                    for k, v in self.selected.items()
                    if k not in ("model", "release", "device", "installation")
                )
            ),
            self.selected.get("installation"),
        )

    def on_input_changed(self) -> None:
        if self.active and self.initial and not self.pending:
            if self.catalog:
                self.recalculate()
            elif self.confirming:
                self.confirming = ""
                self.reload()

    def describe(self, text: str, message: str, tone: str = "normal") -> None:
        if not self.catalog:
            return
        actions = ["model", "release", "device"]
        if all(self.selected.get(k) for k in ("model", "release", "device")):
            actions.append("rank")
        if self.register:
            actions.extend(("import_gguf", "install"))
        if self.catalog.fields:
            actions.extend(("settings", *self.catalog.roles))
        if self.overrides or self.selected.keys() - {"model", "release", "device"}:
            actions.append("reset")
        if self.projection:
            actions.append("save")
            if self.projection.preset:
                actions.append("preset")
        notes = [*self.catalog.warnings, text]
        if self.previous and self.previous.draft.name != self.name_input.value:
            notes.append(f"Saved profile: {self.profile_label} · revision {self.previous.revision}")
        if self.imported:
            notes.extend(f"At import: {plain(x)}" for x in self.imported.blockers)
        notes.extend(f"{plain(k)}: {plain(v)}" for k, v in self.selected.items())
        if self.imported:
            notes.append("Original requirements: " + plain(self.imported.requirements))
        try:
            explicit = self.options()
        except Problem:
            explicit = self.overrides
        notes.append("Explicit settings: " + plain(canonical(explicit)))
        self.present("\n".join(notes), message, tone, actions=tuple(actions))

    def recalculate(self) -> None:
        self.reads.stop()
        self.confirming = ""
        self.projection = None
        try:
            draft = self.draft()
        except Problem as error:
            self.describe(explain(error), "Draft incomplete / check inputs", "warning")
            self.restore_scroll()
            return
        cached = self.cached
        previous = self.previous
        device = self.device
        self.describe("Checking selected inputs…", "Estimating…")
        self.reads.start(
            lambda: self.service.inspect(draft, previous, cached=cached, expected_hardware=device),
            lambda result: self.projected(draft, result),
        )

    def projected(self, draft: Draft, result: Projection | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.describe(explain(result), "Check settings and selection / F4 device", "warning")
            self.restore_scroll()
            return
        self.projection = result
        self.reviewed = draft
        self.cached = result.inputs
        self.describe(estimate(result), "Draft only / F5 settings / Ctrl+S save")
        self.restore_scroll()

    def restore_scroll(self) -> None:
        if self.return_scroll:
            self.evidence.scroll_to(y=self.return_scroll, animate=False)
            self.return_scroll = 0.0

    def rank(self, catalog: Choices) -> None:
        try:
            draft = self.draft()
        except Problem as error:
            self.describe(explain(error), "Complete the draft before comparing", "warning")
            return

        def compared(result: tuple[Row, ...] | Problem) -> None:
            if not self.active:
                return
            if isinstance(result, Problem):
                if result.reason == Reason.CHANGED:
                    self.projection = None
                    self.cached = None
                self.describe(explain(result), "Comparison unavailable / check inputs", "warning")
            else:
                self.pick("model", replace(catalog, rows={**catalog.rows, "model": result}))

        self.present("Verifying registered variants and enabled assets…", "Comparing variants…")
        device = self.device
        self.reads.start(
            lambda: compare(self.service, draft, catalog.rows["model"], expected_hardware=device),
            compared,
        )

    def choose_device(self, catalog: Choices) -> None:
        def observed(devices: tuple[tuple[Row, GPU], ...] | Problem) -> None:
            if not self.active:
                return
            if isinstance(devices, Problem):
                self.return_scroll = 0.0
                self.describe(explain(devices), "Device inspection unavailable", "warning")
                return
            rows = tuple(row for row, _ in devices)
            self.pick("device", replace(catalog, rows={**catalog.rows, "device": rows}), devices)

        self.projection = None
        self.return_scroll = self.evidence.scroll_y
        self.present("Inspecting available devices…", "Reading devices…")
        self.reads.start(self.service.device_choices, observed)

    def pick(self, key: str, catalog: Choices, devices: tuple[tuple[Row, GPU], ...] = ()) -> None:
        current = self.selected.get(key)
        if key == "release":
            picker = self.pick_release(current or "")
        else:
            rows = catalog.rows.get(key, catalog.rows["model"])
            target = None
            if current:
                revision = next((r.revision for r in rows if r.key == current), "")
                if key == "device":
                    revision = str(self.device.unique_id) if self.device else ""
                target = Target(self.snapshot.store, current, revision)
            picker = ResourcePicker(
                replace(self.snapshot, scope=Workspace.MODELS, rows=rows), target
            )
            picker.heading = "Choose " + ("primary model" if key == "model" else key)

        def chosen(value: Target | None) -> None:
            if value:
                device = next(
                    (
                        gpu
                        for row, gpu in devices
                        if (row.key, row.revision) == (value.key, value.revision)
                    ),
                    None,
                )
                self.picked = key, value, device
            self.reload()

        self.reads.stop()
        self.app.push_screen(picker, chosen)

    def edit_settings(self, catalog: Choices) -> None:
        try:
            options = self.options()
        except Problem as error:
            self.describe(explain(error), "Fix context first", "warning")
            return

        def validate(values: Options) -> None:
            resolve(catalog.fields, values)

        def applied(values: Options | None) -> None:
            if values is not None:
                self.apply_options(values)
            self.recalculate()

        self.reads.stop()
        self.app.push_screen(SettingsEditor(catalog.fields, options, validate), applied)

    def apply_options(self, values: Options) -> None:
        self.overrides = values
        self.context_input.value = str(dict(values).get("context", ""))

    @property
    def profile_label(self) -> str:
        if self.previous:
            return plain(self.previous.draft.name)
        return plain(self.name_input.value).strip() or "New profile"

    @property
    def controls_origin(self) -> ControlsOrigin:
        return ControlsOrigin(self.profile_label, self.message, "Profile tasks")

    @property
    def exit_warning(self) -> str:
        if self.initial and (
            self.picked or self.import_return or self.initial != self.fingerprint()
        ):
            consequence = (
                "The saved profile stays unchanged."
                if self.previous
                else "This new profile will not be saved."
            )
            return f"{self.profile_label}  ·  Unsaved profile settings\n{consequence}"
        return ""

    def request_discard(self) -> None:
        self.reads.stop()
        focus, draft = self.focused, self.fingerprint()
        target = self.profile_label
        consequence = (
            "The saved profile stays unchanged."
            if self.previous
            else "This new profile will not be saved."
        )

        def returned(result: Result | None) -> None:
            if not self.active:
                return
            if result and result.action.id == "discard.confirm" and self.fingerprint() == draft:
                self.dismiss()
                return
            if not self.catalog or not self.projection:
                self.reload()
            if focus and focus.is_mounted and focus.display and not focus.disabled:
                self.set_focus(focus, scroll_visible=False)

        self.app.push_screen(
            Decision(
                "discard",
                target=f"Configure profile / {target}",
                state="Unsaved",
                question=f"Discard edits to {target}?",
                effects=f"The unsaved profile settings will be lost.\n{consequence}",
                hint="Keep editing to review or save the draft.",
            ),
            returned,
        )

    def dispatch(self, item: Action) -> None:
        if not self.active or self.pending or not item.availability(self.context):
            return
        if item.command == "back" and self.exit_warning:
            self.request_discard()
            return
        if item.context != "form":
            super().dispatch(item)
            return
        action = item.id.split(".")[1]
        catalog = self.catalog
        if not catalog:
            return
        if action == "rank":
            self.rank(catalog)
        elif action == "device":
            self.choose_device(catalog)
        elif item.destination == "picker":
            self.pick(action, catalog)
        elif action == "settings":
            self.edit_settings(catalog)
        elif action == "reset":
            if self.confirming != action:
                self.confirming = action
                self.describe(
                    "Clear overrides, optional roles and installation pin?",
                    "Choose Reset options again to confirm",
                    "warning",
                )
                return
            self.selected = {
                k: v for k, v in self.selected.items() if k in ("model", "release", "device")
            }
            self.apply_options(())
            self.recalculate()
        elif action == "preset" and self.projection and self.projection.preset:
            self.apply_options(self.projection.preset.effective)
            self.recalculate()
        elif action in ("import_gguf", "install") and self.register:
            self.reads.stop()
            focus, draft_fingerprint = self.focused, self.fingerprint()

            def returned(result: Result | None) -> None:
                if not self.active:
                    return
                if isinstance(result, ImportChoice) and action == "import_gguf":
                    self.import_return = (result.imported, draft_fingerprint)
                self.registration_focus = focus
                self.reload()

            self.app.push_screen(self.register(action), returned)
        elif action == "save" and self.projection:
            try:
                draft = self.draft()
            except Problem:
                self.recalculate()
                return
            if draft != self.reviewed:
                self.recalculate()
                return
            self.pending = True
            self.reads.stop()
            self.present("Saving references only…", "Saving…")
            for control in self.controls:
                control.disabled = True
            self.app.run_worker(self.save(draft, self.projection.hardware), group="profiles")

    async def save(self, draft: Draft, device: GPU) -> None:
        profiles = self.service.profiles
        try:
            if self.previous:
                self.saved = await asyncio.to_thread(
                    profiles.edit,
                    self.previous.id,
                    self.previous.revision,
                    draft,
                    expected_hardware=device,
                )
            else:
                self.saved = await asyncio.to_thread(
                    profiles.create, draft, expected_hardware=device
                )
        except Problem as error:
            self.saved = error
        if self.active:
            self.finish_save()

    def finish_save(self) -> None:
        self.pending = False
        if isinstance(self.saved, Profile):
            self.dismiss(Result(lookup("editor.save"), self.saved.id))
        elif isinstance(self.saved, Problem):
            for control in self.controls:
                control.disabled = False
            if self.saved.reason == Reason.CHANGED:
                self.projection = None
            self.describe(explain(self.saved), "Not saved / keep editing", "failed")
            self.saved = None
