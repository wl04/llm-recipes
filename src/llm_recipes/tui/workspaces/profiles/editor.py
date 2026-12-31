"""An editable local draft. No registration or execution follows a save."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Input, Select, Static

from llm_recipes.application.contracts import GPU, Row, Setting, Snapshot, Workspace
from llm_recipes.application.models.workspace import ImportedVariant
from llm_recipes.application.profiles import Draft, Profile
from llm_recipes.application.profiles.portable import Imported, parse_portable
from llm_recipes.application.profiles.ranking import compare
from llm_recipes.application.profiles.workspace import Evidence, ProfileWorkspace, Projection
from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar, canonical
from llm_recipes.domain.settings import resolve
from llm_recipes.tui.components.bar import PointerButton
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import Decision, Dialog, Result
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.settings.editor import SettingsEditor
from llm_recipes.tui.settings.native import INLINE, NativeRow, origin
from llm_recipes.tui.workspaces.models.import_model import ImportChoice
from llm_recipes.tui.workspaces.runtimes.build import RuntimeChoice

from .devices import DevicePicker, Devices
from .presentation import amount, capacity_notice, estimate, exceeds_vram


@dataclass(frozen=True, slots=True)
class Choices:
    profile: Profile | None
    rows: dict[str, tuple[Row, ...]]
    fields: tuple[Setting, ...]
    roles: tuple[str, ...]
    warnings: tuple[str, ...]
    release: str
    devices: Devices
    family: str = ""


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
    Editor.-wide #draft-identity { height: 100%; margin: 0 3 0 0; }
    Editor.-wide #draft-effective { height: 100%; }
    Editor .caption { height: 1; color: $secondary; text-style: bold; }
    Editor Horizontal.entry { height: 1; }
    Editor.-roomy .caption { height: 2; }
    Editor .entry Static { width: 10; }
    Editor .entry Input { width: 1fr; }
    Editor #native-dependency, Editor #context-limits {
        height: 1; text-wrap: nowrap; text-overflow: ellipsis;
    }
    Editor #context-limits { color: $text-muted; }
    Editor #native-dependency.-warning { color: $warning; }
    Editor NativeRow .setting-unit { width: 17; }
    Editor #profile-estimate { height: auto; }
    Editor .caption Static { width: 1fr; }
    Editor .caption Button { width: auto; height: 1; }
    Editor .resource { width: 1fr; height: 1; content-align: left middle; }
    Editor.-roomy #draft-identity .entry, Editor.-roomy .resource,
    Editor.-roomy #draft-effective .optional { margin-bottom: 1; }
    Editor.-roomy NativeRow { margin-top: 1; }
    Editor.-roomy NativeRow.entry { margin-top: 0; }
    Editor .resource, Editor .caption Button {
        border: none !important; padding: 0 1; background: $surface; color: $text;
    }
    Editor .resource.-needed { color: $warning; text-style: bold; }
    Editor .resource:focus, Editor .caption Button:focus {
        background: $primary; color: $launcher-on-focus; text-style: bold;
    }
    Editor:nocolor .resource:focus, Editor:nocolor .caption Button:focus {
        text-style: bold reverse;
    }
    Editor #overrides { height: 2; color: $text; text-overflow: ellipsis; }
    Editor .optional { display: none; height: auto; }
    Editor.-expanded .optional { display: block; }
    Editor.-expanded #overrides { display: none; }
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
        pick_release: Callable[[str], Dialog],
        focus_blocker: bool = False,
    ) -> None:
        super().__init__("editor", reads, snapshot.offline, self.load, self.populate)
        self.service = service
        self.snapshot = snapshot
        self.target = target
        self.imported = imported
        self.register = register
        self.pick_release = pick_release
        self.focus_blocker = focus_blocker
        self.previous: Profile | None = None
        self.catalog: Choices | None = None
        self.cached: Evidence | None = None
        self.projection: Projection | None = None
        self.conversion_pending = False
        self.selected: dict[str, str] = {"model": variant} if variant else {}
        self.device = imported.hardware if imported else None
        self.overrides: Options = ()
        self.name_input = Input(
            id="profile-name", placeholder="Enter a profile name", compact=True, max_length=128
        )
        self.port = Input(value="5190", id="profile-port", compact=True, max_length=5)
        self.served = Input(value="local-api", id="profile-served", compact=True, max_length=96)
        self.native = {
            row.key: row
            for row in (
                NativeRow("context", "Context"),
                NativeRow("vision", "CPU vision", "F7 Projector…"),
                NativeRow("mtp", "MTP drafting", "F8 MTP…"),
                NativeRow("cache_bits", "KV cache precision"),
                NativeRow("draft", "Draft model", "F9 Draft…"),
            )
        }
        context = self.native["context"].control
        assert isinstance(context, Input)
        self.context_input = context
        self.controls = (self.name_input, self.served, self.port, context)
        self.settings_heading = Static("Launch estimate")
        self.more = PointerButton("Alt+T More settings", id="profile-more", flat=True)
        self.advanced = PointerButton("F5 Advanced", id="profile-advanced", flat=True)
        self.advanced.display = False
        self.summary = Static(id="overrides")
        self.limits = Static(id="context-limits")
        self.dependency = Static(id="native-dependency")
        for control in self.controls:
            control.disabled = True
        self.heading = ScreenHeading()
        self.panels = Vertical(id="draft-panels")
        self.evidence = VerticalScroll()
        self.return_scroll = 0.0
        self.body = Static(id="profile-estimate")
        self.selectors = {
            key: PointerButton(id=f"profile-{key}", flat=True)
            for key in ("model", "release", "device")
        }
        for selector in self.selectors.values():
            selector.add_class("resource")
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
                with Horizontal(classes="caption"):
                    yield Static("Profile")
                    yield self.more
                with Horizontal(classes="entry"):
                    yield Static("Name")
                    yield self.name_input
                yield from self.selectors.values()
                yield self.summary
                with Vertical(classes="optional"):
                    with Horizontal(classes="entry"):
                        yield Static("API ID")
                        yield self.served
                    with Horizontal(classes="entry"):
                        yield Static("Port")
                        yield self.port
            with Vertical(id="draft-effective", classes="draft-panel"):
                with Horizontal(classes="caption"):
                    yield self.settings_heading
                    yield self.advanced
                with Vertical(classes="optional"):
                    yield self.native["context"]
                    yield self.limits
                    for key, row in self.native.items():
                        if key != "context":
                            yield row
                    yield self.dependency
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
        for key in ("model", "release"):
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
        family = ""
        devices = Devices()
        if release:
            try:
                fields = self.service.profiles.descriptors(release)
                bundle = self.service.materials.release(release)
                family = bundle.family
                adapter = self.service.adapter(bundle)
                devices = Devices.observe(self.service, bundle.architecture)
                roles = tuple(role for role, _ in adapter.assets)
                if "projector" in roles:
                    rows["projector"] = self.service.choices("projector")
            except Problem as error:
                warnings.append(explain(error))
        return Choices(profile, rows, fields, roles, tuple(warnings), release, devices, family)

    def show_heading(self, state: str = "Draft") -> None:
        title = "Edit" if self.target else "Import" if self.imported else "New"
        target = f"{title} profile"
        if self.previous:
            target += f" · revision {self.previous.revision} / {self.profile_label}"
        self.heading.show_target(target, state, detail="Save does not prepare or start")

    def reload(self, *, manual: bool = False) -> None:
        if self.saved and self.active:
            self.finish_save()
            return
        if self.pending or not self.active:
            return
        self.confirming = ""
        self.catalog = None
        if (
            self.focused
            and isinstance(self.focused.parent, NativeRow)
            and self.focused.parent.key != "context"
        ):
            if self.registration_focus is None:
                self.registration_focus = self.focused
            self.set_focus(self.evidence, scroll_visible=False)
        self.native["context"].reset.disabled = True
        for key, row in self.native.items():
            if key != "context":
                row.disabled = True
        if self.picked or self.import_return or manual:
            self.return_scroll = 0.0
        elif not self.return_scroll:
            self.return_scroll = self.evidence.scroll_y
        self.show_heading()
        for selector in self.selectors.values():
            selector.label = "Reading available choices…"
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
        self.native["context"].reset.disabled = False
        for row in self.native.values():
            row.disabled = False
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
                self.apply_options(draft.settings)
            elif self.imported:
                self.apply_options(self.overrides)
            self.initial = self.fingerprint()
            for control in self.controls:
                control.disabled = False
            self.set_focus(self.name_input, scroll_visible=False)
        self.bind_sole_device(choices.devices)
        self.context_input.placeholder = self.default_context()
        self.recalculate()
        focus, self.registration_focus = self.registration_focus, None
        if (
            focus
            and focus.is_mounted
            and focus.display
            and not focus.disabled
            and (not isinstance(focus.parent, NativeRow) or self.focused is self.evidence)
        ):
            self.set_focus(focus, scroll_visible=False)

    def bind_sole_device(self, devices: Devices) -> None:
        if self.device or self.target or self.imported or len(devices.candidates) != 1:
            return
        _, self.device = devices.candidates[0]
        self.selected["device"] = self.device.claim

    def default_context(self) -> str:
        for setting in self.catalog.fields if self.catalog else ():
            if setting.key == "context":
                return f"Release default: {setting.default}"
        return "Select a runtime"

    def next_choice(self, catalog: Choices) -> str:
        for key in ("model", "release"):
            selected = self.selected.get(key)
            if not any(row.key == selected for row in catalog.rows[key]):
                return key
        if not catalog.fields:
            return "release"
        return "device" if catalog.devices.blocker(self.device) else ""

    def import_needed(self, catalog: Choices) -> bool:
        return self.register is not None and not catalog.rows["model"] and not catalog.warnings

    def choice_label(self, catalog: Choices, key: str) -> str:
        if key == "device":
            gpu = self.device
            if gpu and not catalog.devices.blocker(gpu):
                return f"{gpu.gfx} · {gpu.pci} · {amount(gpu.vram_bytes)}"
            if not catalog.release:
                if gpu:
                    return f"{gpu.gfx} · {gpu.pci} · Select runtime to check"
                return "Select a runtime first"
            return "Choose a compatible GPU" if catalog.devices.candidates else "Recheck GPUs"
        selected = self.selected.get(key)
        row = next((r for r in catalog.rows[key] if r.key == selected), None)
        if row:
            if sum(r.label == row.label for r in catalog.rows[key]) > 1:
                return f"{row.label} / {row.key[:12]}"
            return row.label
        if key == "model" and self.import_needed(catalog):
            return "Import model"
        action = "Choose model" if key == "model" else "Choose runtime"
        return action + (" · selection unavailable" if selected else "")

    def show_choices(self, catalog: Choices) -> None:
        needed = self.next_choice(catalog)
        labels = {"model": "F2 Model", "release": "F3 Runtime", "device": "F4 Device"}
        for key, button in self.selectors.items():
            detail = self.choice_label(catalog, key)
            button.set_class(needed == key, "-needed")
            prefix = "Enter " if needed == key and self.name_input.value.strip() else ""
            button.label = Text(plain(f"{labels[key]:12}  {prefix}{detail}"))

    def show_tuning(self, expanded: bool) -> None:
        self.set_class(expanded, "-expanded")
        self.more.label = "Alt+T Less" if expanded else "Alt+T More settings"
        family = {"strata": "Strata", "tabbyapi": "TabbyAPI", "radiance": "Radiance"}
        title = family.get(self.catalog.family) if self.catalog else None
        self.advanced.display = bool(expanded and self.catalog and self.catalog.fields)
        self.settings_heading.update(
            f"{title} settings" if expanded and title else "Launch estimate"
        )

    def reveal_setting(self, key: str) -> None:
        expanded = self.has_class("-expanded")
        self.show_tuning(True)
        if self.focus_blocker or not expanded:
            if key in self.native and self.native[key].display:
                control: Widget = self.native[key].control
            else:
                control = {"port": self.port, "served": self.served}.get(key, self.advanced)
            self.set_focus(control, scroll_visible=False)
            self.focus_blocker = False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # Enter belongs to the focused input or button, never the estimate pane.
        if action == "inspect_action" and parameters == ("editor.save", "enter"):
            return False
        return super().check_action(action, parameters)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input not in self.controls or not self.active or self.pending or not self.catalog:
            return
        event.stop()
        if self.projection:
            self.dispatch(lookup("editor.save"))
        elif not self.name_input.value.strip():
            self.name_input.focus()
        elif key := self.next_choice(self.catalog):
            self.choose_resource(key)
        else:
            self.focus_blocker = True
            self.recalculate()

    def choose_resource(self, key: str) -> None:
        if key == "model" and self.catalog and self.import_needed(self.catalog):
            key = "import_gguf"
        self.dispatch(lookup(f"editor.{key}"))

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
                raise Problem(Reason.INVALID, "Context requires an integer token count", "context")
            values["context"] = int(text)
        else:
            values.pop("context", None)
        return tuple(sorted(values.items()))

    def draft(self, *, candidate: GPU | None = None) -> Draft:
        if not self.port.value.isascii() or not self.port.value.isdecimal():
            raise Problem(Reason.INVALID, "Use a port between 1 and 65535")
        device = candidate.claim if candidate else self.selected.get("device", "")
        missing = [k for k in ("model", "release") if not self.selected.get(k)]
        if not device:
            missing.append("device")
        if missing:
            raise Problem(Reason.MISSING, "Choose " + ", ".join(missing))
        return Draft(
            self.name_input.value,
            self.selected["model"],
            self.selected["release"],
            device,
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

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        row = event.checkbox.parent
        if isinstance(row, NativeRow) and event.checkbox.value == event.value:
            self.change_native(row, event.value)

    def on_select_changed(self, event: Select.Changed) -> None:
        row = event.select.parent
        if (
            isinstance(row, NativeRow)
            and event.value == event.select.value
            and isinstance(event.value, int)
            and 0 <= event.value < len(row.choices)
        ):
            self.change_native(row, row.choices[event.value])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self.more:
            self.dispatch(lookup("editor.tuning"))
            return
        if event.button is self.advanced:
            self.dispatch(lookup("editor.settings"))
            return
        for key, selector in self.selectors.items():
            if event.button is selector:
                self.choose_resource(key)
                return
        row = event.button.parent
        if not isinstance(row, NativeRow) or not self.active or self.pending or not row.display:
            return
        if event.button is row.reset and row.reset.display:
            self.change_native(row, None)
            row.control.focus()
        elif event.button is row.picker:
            role = "projector" if row.key == "vision" else row.key
            self.dispatch(lookup(f"editor.{role}"))

    def change_native(self, row: NativeRow, value: Scalar) -> None:
        if not self.active or self.pending or not self.catalog or not row.display:
            return
        if row.key == "context":
            self.context_input.value = ""
            return
        values = dict(self.overrides)
        if value is None:
            values.pop(row.key, None)
        else:
            values[row.key] = value
        self.overrides = tuple(sorted(values.items()))
        self.recalculate()

    def show_native(self, catalog: Choices) -> None:
        saved = dict(self.previous.draft.settings) if self.previous else {}
        values = dict(self.overrides)
        text = self.context_input.value
        if text:
            values["context"] = int(text) if text.isascii() and text.isdecimal() else text
        fields = {item.key: item for item in catalog.fields}
        for key, row in self.native.items():
            setting = fields.get(key)
            if not setting:
                row.display = key == "context"
                row.reset.display = bool(text)
                continue
            row.show_value(setting, values.get(key, setting.default), origin(key, values, saved))
        context = fields.get("context")
        self.limits.display = bool(context)
        if context:
            self.limits.update(
                f"Default {context.default} · {context.minimum}-{context.maximum} tokens"
                f" · step {context.multiple_of}"
            )
        self.show_dependency(
            "i8 · fixed  /  One text slot · fixed" if catalog.family == "radiance" else ""
        )

    def show_dependency(self, detail: str, *, warning: bool = False) -> None:
        self.dependency.display = bool(detail)
        self.dependency.set_class(warning, "-warning")
        self.dependency.update(Text(plain(detail)))

    def draft_conversion(self) -> bool | None:
        if self.projection and "draft" in dict(self.projection.inputs.roles):
            for check in self.projection.plan.assessment.compatibility.checks:
                if check.subject == "draft" and check.supported:
                    return check.preparation
        return None

    def on_input_changed(self) -> None:
        if self.active and self.initial and not self.pending:
            if self.catalog:
                self.recalculate()
            elif self.confirming:
                self.confirming = ""
                self.reload()

    def describe(
        self, text: str, message: str, tone: str = "normal", *, checking_draft: bool = False
    ) -> None:
        if not self.catalog:
            return
        self.show_choices(self.catalog)
        self.show_tuning(self.has_class("-expanded"))
        actions = ["model", "release", "device", "tuning"]
        if all(self.selected.get(k) for k in ("model", "release", "device")):
            actions.append("rank")
        if self.register:
            actions.extend(("import_gguf", "install"))
        if self.catalog.fields:
            if not checking_draft:
                actions.append("settings")
            actions.extend(self.catalog.roles)
        if (
            self.overrides
            or self.context_input.value
            or self.selected.keys() - {"model", "release", "device"}
        ):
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
        overrides = [f"{key}: {value}" for key, value in explicit]
        if self.port.value != "5190":
            overrides.append(f"Port: {self.port.value}")
        if self.served.value != "local-api":
            overrides.append(f"API ID: {self.served.value}")
        overrides.extend(
            f"{key}: {value}" for key, value in self.selected.items() if key not in self.selectors
        )
        self.summary.update(
            Text(plain("Overrides · " + " · ".join(overrides)) if overrides else "")
        )
        notes.append("Explicit settings: " + plain(canonical(explicit)))
        self.present("\n".join(notes), message, tone, actions=tuple(actions))

    def recalculate(self) -> None:
        self.reads.stop()
        self.confirming = ""
        self.projection = None
        self.conversion_pending = False
        self.show_heading()
        if self.catalog:
            self.show_native(self.catalog)
            needed = self.next_choice(self.catalog)
            if self.focus_blocker and needed:
                self.set_focus(self.selectors[needed], scroll_visible=False)
                self.focus_blocker = False
            if needed in ("model", "release"):
                action = self.choice_label(self.catalog, needed)
                hint = (
                    f"Enter {action}" if self.name_input.value.strip() else "Enter a profile name"
                )
                self.describe(action, hint, "warning")
                self.restore_scroll()
                return
            try:
                if self.catalog.fields:
                    resolve(self.catalog.fields, self.options())
            except Problem as error:
                key = error.resource
                remedy = "Fix context" if key == "context" else "F5 Settings"
                if key in INLINE and key != "context":
                    remedy = f"Check {self.native[key].caption} or Reset"
                if key == "draft_bits":
                    remedy = "F5 Reset precision or enable draft"
                self.reveal_setting(key)
                self.show_dependency(f"{key or 'Settings'}: {error.detail}", warning=True)
                self.describe(explain(error), remedy, "warning")
                self.restore_scroll()
                return
            if self.catalog.release and (blocker := self.catalog.devices.blocker(self.device)):
                devices = self.catalog.devices
                state = "Needs a GPU" if devices.candidates else "Blocked"
                self.show_heading("Inspection failed" if devices.failure else state)
                hint = "F4 Choose device" if self.catalog.devices.candidates else "F4 Recheck GPUs"
                self.describe(blocker, hint + " · draft preserved", "warning")
                self.restore_scroll()
                return
        try:
            draft = self.draft()
        except Problem as error:
            if error.detail.startswith("API ID"):
                self.reveal_setting("served")
            elif error.detail.startswith("Use a port"):
                self.reveal_setting("port")
            elif self.focus_blocker:
                self.name_input.focus()
                self.focus_blocker = False
            self.describe(explain(error), "Draft incomplete / check inputs", "warning")
            self.restore_scroll()
            return
        cached = self.cached
        previous = self.previous
        device = self.device
        checking_draft = bool(dict(draft.settings).get("draft") and "draft" in self.selected)
        self.conversion_pending = checking_draft
        self.describe(
            "Checking selected inputs…",
            "Checking draft conversion…" if checking_draft else "Estimating…",
            checking_draft=checking_draft,
        )
        self.reads.start(
            lambda: self.service.inspect(draft, previous, cached=cached, expected_hardware=device),
            lambda result: self.projected(draft, device, result),
        )

    def projected(self, draft: Draft, device: GPU | None, result: Projection | Problem) -> None:
        if not self.active or device != self.device:
            return
        try:
            if draft != self.draft():
                return
        except Problem:
            return
        self.conversion_pending = False
        if isinstance(result, Problem):
            self.describe(explain(result), "Check settings and selection / F4 device", "warning")
            self.restore_scroll()
            return
        for check in result.plan.assessment.compatibility.checks:
            if check.subject in ("device", draft.device) and not check.supported:
                if self.focus_blocker:
                    self.set_focus(self.selectors["device"], scroll_visible=False)
                    self.focus_blocker = False
                self.describe(check.reason, "F4 Choose a compatible GPU", "warning")
                self.restore_scroll()
                return
        self.projection = result
        self.reviewed = draft
        self.cached = result.inputs
        hint = "Save profile only · Ctrl+S also saves"
        tone = "normal"
        if notice := capacity_notice(result):
            if exceeds_vram(result):
                self.show_heading("Warning")
                hint = "Estimate only · F4 Choose another GPU or Ctrl+S Save profile"
            else:
                hint = plain(notice)
            tone = "warning"
        conversion = self.draft_conversion()
        if conversion is not None:
            self.show_dependency(
                "Unquantized · F5 conversion precision"
                if conversion
                else "Native EXL3 · no conversion"
            )
        for check in result.plan.assessment.compatibility.checks:
            if self.focus_blocker and not check.supported and check.subject not in INLINE:
                self.set_focus(self.selectors["model"], scroll_visible=False)
                hint = f"F2 Choose model · {check.reason}"
                tone = "warning"
                break
            if check.supported and check.subject == "vision" and dict(draft.settings).get("vision"):
                self.show_dependency("Projector · matching BF16 reference")
            if check.supported and check.subject == "mtp" and dict(draft.settings).get("mtp"):
                self.show_dependency("MTP · matching tensors")
            if check.subject in INLINE and not check.supported:
                tone = "warning"
                hint = {
                    "vision": "F7 Choose projector or turn CPU vision off",
                    "mtp": "F8 Choose MTP tensors or turn MTP off",
                    "draft": "F9 Choose matching draft or turn drafting off",
                    "context": "Check model context limit",
                }.get(check.subject, check.remedy)
                self.reveal_setting(check.subject)
                self.show_dependency(f"{check.subject}: {check.reason}", warning=True)
                break
        self.focus_blocker = False
        self.describe(estimate(result), hint, tone)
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
        architecture = catalog.devices.architecture
        if not architecture:
            self.describe("Select a verified runtime first", "F3 Choose runtime", "warning")
            return

        def observed(devices: Devices | Problem) -> None:
            if not self.active or self.catalog is not catalog:
                return
            if isinstance(devices, Problem):
                devices = Devices(architecture, failure=explain(devices))
            self.catalog = replace(catalog, devices=devices)
            self.bind_sole_device(devices)
            self.show_choices(self.catalog)
            if not devices.candidates or (
                not catalog.devices.candidates and not devices.blocker(self.device)
            ):
                self.return_scroll = 0.0
                self.recalculate()
                return
            try:
                draft = self.draft(candidate=devices.candidates[0][1])
            except Problem:
                draft = None
            picker = DevicePicker(
                self.snapshot, devices, self.device, self.reads, self.service, draft, self.previous
            )

            def chosen(value: Target | None) -> None:
                if value:
                    for row, gpu in devices.candidates:
                        if (row.key, row.revision) == (value.key, value.revision):
                            self.picked = "device", value, gpu
                            self.registration_focus = self.evidence
                            break
                self.reload()

            self.app.push_screen(picker, chosen)

        self.projection = None
        self.return_scroll = self.evidence.scroll_y
        self.present("Inspecting available devices…", "Reading devices…")
        self.reads.start(lambda: Devices.observe(self.service, architecture), observed)

    def pick(self, key: str, catalog: Choices) -> None:
        current = self.selected.get(key)

        def chosen(value: Target | None) -> None:
            if value:
                self.picked = key, value, None
                if key in ("model", "release"):
                    self.registration_focus = self.name_input
            self.reload()

        self.reads.stop()
        if key == "release":
            self.app.push_screen(
                self.pick_release(current or ""),
                lambda result: chosen(result.target if isinstance(result, RuntimeChoice) else None),
            )
            return
        rows = catalog.rows.get(key, catalog.rows["model"])
        target = None
        if current:
            revision = next((r.revision for r in rows if r.key == current), "")
            target = Target(self.snapshot.store, current, revision)
        picker = ResourcePicker(replace(self.snapshot, scope=Workspace.MODELS, rows=rows), target)
        picker.heading = "Choose " + ("primary model" if key == "model" else key)
        picker.choice_label = f"Use {key}"
        self.app.push_screen(picker, chosen)

    def edit_settings(self, catalog: Choices) -> None:
        if self.conversion_pending:
            # More can interrupt inspection and return through a different action.
            self.recalculate()
            return
        try:
            options = self.options()
        except Problem as error:
            self.describe(explain(error), "Fix context first", "warning")
            return

        def validate(values: Options) -> None:
            resolve(catalog.fields, values)

        original = self.fingerprint()

        def applied(values: Options | None) -> None:
            if values is not None and self.fingerprint() == original:
                self.overrides = tuple(sorted((k, v) for k, v in values if k != "context"))
            self.recalculate()

        self.reads.stop()
        modal = SettingsEditor(
            catalog.fields,
            options,
            validate,
            inline=INLINE.intersection(field.key for field in catalog.fields),
            conversion=self.draft_conversion(),
        )
        self.app.push_screen(modal, applied)

    def apply_options(self, values: Options) -> None:
        options = dict(values)
        self.context_input.value = str(options.pop("context", ""))
        self.overrides = tuple(sorted(options.items()))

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
        if action == "tuning":
            expanded = not self.has_class("-expanded")
            self.show_tuning(expanded)
            self.set_focus(self.served if expanded else self.name_input, scroll_visible=False)
        elif action == "rank":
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
            if draft != self.reviewed or self.device != self.projection.hardware:
                self.recalculate()
                return
            self.pending = True
            self.reads.stop()
            self.present("Saving references only…", "Saving…")
            for row in self.native.values():
                row.disabled = True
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
            for row in self.native.values():
                row.disabled = False
            for control in self.controls:
                control.disabled = False
            if self.saved.reason in (
                Reason.CHANGED,
                Reason.UNAVAILABLE,
                Reason.DENIED,
                Reason.MISSING,
                Reason.FAILED,
                Reason.UNSUPPORTED,
            ):
                self.projection = None
            self.describe(explain(self.saved), "Not saved / keep editing", "failed")
            self.saved = None
