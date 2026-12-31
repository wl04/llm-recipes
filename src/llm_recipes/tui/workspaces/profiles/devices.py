"""Release-specific GPU observations and a non-mutating focused preview."""

from dataclasses import dataclass, replace

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from llm_recipes.application.contracts import GPU, Row, Snapshot, Workspace
from llm_recipes.application.profiles import Draft, Profile
from llm_recipes.application.profiles.workspace import ProfileWorkspace, Projection
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.bar import ActionBar
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.observations.reads import Reads, explain

from .presentation import amount, capacity_notice, vram


@dataclass(frozen=True, slots=True)
class Devices:
    architecture: str = ""
    candidates: tuple[tuple[Row, GPU], ...] = ()
    failure: str = ""

    @classmethod
    def observe(cls, service: ProfileWorkspace, architecture: str) -> Devices:
        try:
            observed = service.device_choices()
        except Problem as error:
            return cls(architecture, failure=explain(error))
        claims = [gpu.claim for _, gpu in observed]
        if len(set(claims)) != len(claims) or any(g.vram_bytes <= 0 for _, g in observed):
            return cls(architecture, failure="Ambiguous device identity or unknown VRAM")
        return cls(architecture, tuple(pair for pair in observed if pair[1].gfx == architecture))

    def blocker(self, selected: GPU | None) -> str:
        if self.failure:
            return f"Cannot inspect GPUs · {self.failure}"
        if not self.architecture:
            return "Select a verified runtime to check GPUs"
        if not self.candidates:
            return f"No compatible GPU · requires {self.architecture}"
        if not selected:
            return "Choose a compatible GPU"
        if any(gpu == selected for _, gpu in self.candidates):
            return ""
        if any(gpu.claim == selected.claim for _, gpu in self.candidates):
            return "Selected device was replaced · choose explicitly"
        return f"GPU {selected.pci} unavailable · choose a replacement"


class DevicePicker(ResourcePicker):
    choice_label = "Use device"
    DEFAULT_CSS = """
    DevicePicker { background: $background; }
    DevicePicker #device-panels { height: 1fr; }
    DevicePicker .device-panel { background: $panel; height: 7; padding: 1 2 0 2; }
    DevicePicker #device-list { margin-bottom: 1; }
    DevicePicker #device-panels.-wide { layout: horizontal; }
    DevicePicker #device-panels.-wide .device-panel { width: 1fr; }
    DevicePicker #device-panels.-replacement #device-list { height: 5; }
    DevicePicker #device-panels.-wide #device-list { margin: 0 3 0 0; }
    DevicePicker .caption { height: 1; color: $secondary; text-style: bold; }
    DevicePicker.-roomy .caption { height: 2; }
    DevicePicker #device-list OptionList, DevicePicker #device-list OptionList:focus {
        height: 1fr; border: none; padding: 0; background: $panel; background-tint: transparent;
    }
    DevicePicker #device-preview { height: auto; }
    """

    def __init__(
        self,
        snapshot: Snapshot,
        devices: Devices,
        selected: GPU | None,
        reads: Reads,
        service: ProfileWorkspace,
        draft: Draft | None,
        previous: Profile | None,
    ) -> None:
        rows = tuple(row for row, _ in devices.candidates)
        replacing = selected is not None and bool(devices.blocker(selected))
        self.replacing = replacing
        current = None
        if selected and not replacing:
            current = Target(snapshot.store, selected.claim, str(selected.unique_id))
        super().__init__(replace(snapshot, scope=Workspace.PROFILES, rows=rows), current)
        if self.targets:
            for index, (_, gpu) in enumerate(devices.candidates):
                prompt = f"{gpu.gfx} · {gpu.pci} · {amount(gpu.vram_bytes)}\nID {gpu.unique_id}"
                self.choices.replace_option_prompt_at_index(index, Text(prompt))
        self.suspended = False
        self.devices = devices
        self.reads = reads
        self.service = service
        self.draft = draft
        self.previous = previous
        self.banner = ScreenHeading()
        self.banner.show_target(
            f"GPU {selected.pci} unavailable" if selected and replacing else "Choose device",
            "Needs a GPU" if replacing else "Draft",
            detail="Only Save changes the profile",
        )
        self.preview = Static(id="device-preview")
        self.panels = Vertical(id="device-panels")
        self.caption = "Available replacement" if replacing else "Compatible GPUs"

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Profiles")
        yield self.banner
        with self.panels:
            with Vertical(id="device-list", classes="device-panel"):
                yield Static(self.caption, classes="caption")
                yield self.choices
            with Vertical(classes="device-panel"):
                yield Static("Focused device", classes="caption")
                yield self.preview
        self.bar = ActionBar("picker")
        yield self.bar

    def on_resize(self) -> None:
        columns = self.size.width
        self.banner.align_below_strip(columns)
        margin = frame_margin(columns)
        self.panels.styles.margin = (2, margin, 1, margin)
        self.panels.set_class(columns < 120 and self.replacing, "-replacement")
        self.panels.set_class(columns >= 120, "-wide")
        self.set_class(roomy_rows(self.size), "-roomy")

    def on_screen_suspend(self) -> None:
        self.suspended = True

    def on_screen_resume(self) -> None:
        if self.suspended:
            self.suspended = False
            self.present_selection_bar(self.choices.highlighted)

    def present_selection_bar(self, index: int | None) -> None:
        super().present_selection_bar(index)
        if not self.active or index is None or not self.targets:
            return
        self.reads.stop()
        _, gpu = self.devices.candidates[index]
        identity = f"{gpu.gfx} · {gpu.pci} · {gpu.render}"
        if not self.draft:
            self.preview.update(Text(f"{identity}\nComplete the draft to estimate VRAM"))
            return
        draft = replace(self.draft, device=gpu.claim)
        self.preview.update(Text(f"{identity}\nEstimating…"))

        def show(result: Projection | Problem) -> None:
            if self.active and self.choices.highlighted == index:
                if isinstance(result, Problem):
                    detail = explain(result)
                else:
                    detail = f"{vram(result)}\n{capacity_notice(result)}"
                self.preview.update(Text(f"{identity}\n{detail}"))

        self.reads.start(
            lambda: self.service.inspect(draft, self.previous, expected_hardware=gpu), show
        )
