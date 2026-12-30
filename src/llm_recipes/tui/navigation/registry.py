"""Navigation policy and graph data. Textual owns the live screen stack."""

import re
from dataclasses import dataclass, replace
from enum import StrEnum

from llm_recipes.application.contracts import Workspace

ROOTS = tuple(scope.value for scope in Workspace)
FORMS = (
    "versions",
    "bundle",
    "artifacts",
    "discover",
    "import_gguf",
    "editor",
    "portable",
    "export",
    "duplicate",
    "rename",
    "remove",
    "benchmark",
    "monitor",
    "results",
    "manage",
)
INSPECTIONS = ("diagnostics", "job", "review", "instance", "logs", "connect", "endpoints", *FORMS)
DECISIONS = ("cancel", "reconcile", "discard")
SHELL_DIALOGS = ("details", "filter", "help", "more", "quit", *INSPECTIONS)
DIALOGS = (*SHELL_DIALOGS, *DECISIONS, "picker", "receipt_models")
VIEWS = ("storage", *ROOTS, *DIALOGS, "guard")

FIRST_USE_CHOICES = {
    "shell.new": ("Create a profile", "Choose a model and runtime"),
    "shell.import_gguf": ("Import a model", "Add a local model folder or files"),
    "shell.packaged": ("Build a runtime", "Use a packaged release without a model"),
    "shell.import": ("Import a profile", "Open a saved draft"),
}


class Placement(StrEnum):
    TAB = "tab"
    BACK = "back"
    PRIMARY = "primary"
    SECONDARY = "secondary"
    MORE = "more"
    OVERFLOW = "overflow"
    HINT = "hint"


def display_key(key: str) -> str:
    return {"question_mark": "?", "escape": "Esc"}.get(key, key.title() if len(key) > 1 else key)


@dataclass(frozen=True, slots=True)
class Context:
    owner: str
    row_reason: str = ""
    blocked: bool = False
    job_rows: bool = False
    interactive: bool = False
    actions: tuple[str, ...] = ()
    prepare: bool = False
    instance_rows: bool = False
    quit_blocked: bool = False
    quit_stay: bool = False
    build_details: bool = False
    build_version: str = ""
    quit_discard: bool = False
    inline_actions: tuple[str, ...] = ()
    recovery_view: bool = False
    disabled_reasons: tuple[tuple[str, str], ...] = ()
    empty_instances: bool = False
    workspace: Workspace | None = None
    starter: str = ""
    empty_models: bool = False
    profile_action: str | None = None
    profile_label: str = ""

    @property
    def inventory_enter(self) -> str:
        """Resolve the safe choice independently of footer width and declaration order."""
        if self.owner != "shell":
            return ""
        if self.inline_actions:
            return self.starter if self.starter in self.inline_actions else ""
        if self.empty_models and "import_gguf" in self.actions:
            return "shell.import_gguf"
        if self.empty_instances and "endpoints" in self.actions:
            return "shell.endpoints"
        if self.recovery_view and not self.job_rows:
            return "shell.job_check" if "job_check" in self.actions else ""
        if self.row_reason:
            return ""
        if self.profile_action is not None:
            return self.profile_action
        if self.job_rows:
            return "shell.job"
        if self.instance_rows:
            if "logs" in self.actions:
                return "shell.logs"
            return "shell.instance_details" if "instance_details" in self.actions else ""
        return "shell.details"


@dataclass(frozen=True, slots=True)
class Action:
    id: str
    owner: str
    label: str
    binding: str
    placement: Placement
    context: str
    destination: str = ""
    command: str = ""
    returns: str = "stay"
    recovery: str = "Back"
    scopes: tuple[Workspace, ...] = ()

    @property
    def requires_row(self) -> bool:
        return self.context in (
            "row",
            "selection",
            "preparable profile",
            "instance",
        )

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self.binding.split(",")) if self.binding else ()

    @property
    def shortcut(self) -> str:
        return " / ".join(display_key(key) for key in self.keys)

    @property
    def enter_when_focused(self) -> bool:
        return self.id in {
            "review.build",
            "review.prepare_build",
            "review.use_runtime",
            "import_gguf.done",
            "import_gguf.use_model",
        } or self.id.startswith("import_gguf.approve_")

    @property
    def caption(self) -> str:
        return self.caption_for()

    @property
    def bar_slot(self) -> Placement:
        """Reserve the direct button's reading order even when it lives in More."""
        return Placement.PRIMARY if self.id == "job.reconcile" else self.placement

    def for_inventory(self, context: Context) -> Action:
        if context.profile_action is not None and self.id == "shell.preparation":
            return replace(self, placement=Placement.SECONDARY)
        if self.owner != "shell" or not (primary := context.inventory_enter):
            return self
        if self.id == primary:
            if "enter" in self.keys:
                return self
            binding = ",".join(("enter", *self.keys))
            return replace(self, binding=binding, placement=Placement.PRIMARY)
        if self.placement == Placement.PRIMARY:
            return replace(self, placement=Placement.SECONDARY)
        return self

    def placement_for(self, context: Context | None) -> Placement:
        if self.id in ("editor.tuning", "editor.model", "editor.release", "editor.device"):
            return Placement.OVERFLOW
        if (
            context
            and "inline_build" in context.actions
            and self.id
            in (
                "review.filter_releases",
                "review.installation",
                "review.runtime_advanced",
                "review.install",
                "review.diagnostics",
                "review.quit",
            )
        ):
            return Placement.OVERFLOW
        if context and "outcome" in context.actions:
            return self.bar_slot
        return self.placement

    def label_for(self, context: Context | None = None) -> str:
        if context:
            if self.id == context.profile_action and context.profile_label:
                return context.profile_label
            if self.id == "review.build" and context.build_version:
                return f"Build {context.build_version}"
            if "outcome" in context.actions:
                if self.id == "job.reconcile":
                    return "Check outcome…"
                if self.id == "reconcile.confirm":
                    return "Check outcome"
            if self.id in context.inline_actions and (choice := FIRST_USE_CHOICES.get(self.id)):
                return choice[0]
            if self.id == "shell.details" and context.workspace:
                return {
                    Workspace.PROFILES: "View profile",
                    Workspace.MODELS: "View model",
                    Workspace.RUNTIMES: "View runtime",
                    Workspace.INSTANCES: "View instance",
                    Workspace.JOBS: "View job",
                }[context.workspace]
            if self.id == "shell.instance_details" and context.inventory_enter == self.id:
                return "View instance"
            if self.id == "instance.identity" and "showing_identity" in context.actions:
                return "Show settings"
            if self.id == "connect.examples" and "showing_examples" in context.actions:
                return "Hide examples"
            if self.id == "review.expand" and (
                context.build_details or "progress_details" in context.actions
            ):
                return "Hide details"
        if context and context.owner == "quit":
            if self.id == "quit.back" and context.quit_stay:
                return "Stay"
            if self.id == "quit.confirm" and context.quit_discard:
                return "Quit and discard"
        return self.label

    def caption_for(self, context: Context | None = None) -> str:
        label = self.label_for(context)
        if not self.keys:
            return label
        return f"{display_key(self.keys[0])} {label}"

    def availability(self, current: Context) -> bool | None:
        if self.owner != current.owner:
            return False
        if self.disabled_reason(current):
            return None
        if self.command == "exit" and current.quit_blocked:
            return False
        if current.profile_action is not None and self.id == "shell.details":
            return False
        if self.id == "shell.details" and (current.inline_actions or current.empty_models):
            return False
        if current.recovery_view and self.id in ("shell.details", "shell.filter"):
            return False
        if self.owner == "storage":
            if self.context == "first run" and "recovery" in current.actions:
                return False
            if self.context == "storage recovery" and self.command not in current.actions:
                return False
        if self.context == "row" and (
            current.instance_rows or (self.destination == "job") != current.job_rows
        ):
            return False
        if self.context == "instance" and not current.instance_rows:
            return False
        if self.context == "preparable profile" and not current.prepare:
            return False
        if self.id == "review.back" and "runtime_root" in current.actions:
            return False
        if self.command == "authenticate" and not current.interactive:
            return False
        if self.context == "import mode" and "choose_mode" not in current.actions:
            return False
        if (
            self.context
            in (
                "eligible job",
                "review state",
                "reader state",
                "live connection",
                "managed endpoint",
                "instance inventory",
                "collection",
                "selection",
                "form",
            )
            or self.id in ("shell.stop", "shell.connect", "shell.logs", "shell.instance_details")
        ) and self.id.removeprefix(f"{self.owner}.") not in current.actions:
            return False
        return None if self.reason(current) else True

    def disabled_reason(self, current: Context) -> str:
        return next((reason for key, reason in current.disabled_reasons if key == self.id), "")

    def reason(self, current: Context) -> str:
        if current.blocked and self.placement != Placement.BACK:
            return "Resize to continue"
        if reason := self.disabled_reason(current):
            return reason
        if self.context == "import mode" and self.command not in current.actions:
            return "No current transfer preview"
        if self.requires_row and current.row_reason:
            return current.row_reason
        if self.id == "storage.initialize":
            return current.row_reason
        if self.id == "shell.logs" and "logs" not in current.actions:
            return "Logs unavailable. Refresh to check instance identity and access."
        return ""


def _tab(scope: Workspace) -> Action:
    return Action(
        f"shell.{scope}",
        "shell",
        scope.title(),
        "",
        Placement.TAB,
        "workspace",
        destination=scope,
        returns="retain selection",
        recovery="Choose tab",
    )


def _back(dialog: str) -> Action:
    return Action(
        f"{dialog}.back",
        dialog,
        {"cancel": "Keep running", "discard": "Keep editing", "help": "Close help"}.get(
            dialog, "Back"
        ),
        "escape",
        Placement.BACK,
        "dialog",
        command="back",
        returns="origin",
        recovery="Restore focus",
    )


def _open(
    view: str, label: str, binding: str, placement: Placement, owner: str = "shell"
) -> Action:
    context = "workspace" if owner == "shell" else "dialog"
    if view in ("details", "job"):
        context = "row" if owner == "shell" else "review state"
    elif view in DECISIONS:
        context = "eligible job"
    return Action(
        f"{owner}.{view}",
        owner,
        label,
        binding,
        placement,
        context,
        destination=view,
        returns="origin",
    )


def _authenticate(owner: str) -> Action:
    return Action(
        f"{owner}.authenticate",
        owner,
        "Authenticate and inspect",
        "a",
        Placement.PRIMARY,
        "interactive-required",
        command="authenticate",
        recovery="Retry inspection",
    )


def _refresh(owner: str) -> Action:
    return Action(
        f"{owner}.refresh",
        owner,
        "Refresh",
        "r",
        Placement.OVERFLOW,
        "workspace" if owner == "shell" else "dialog",
        command="refresh",
        recovery="Retry refresh",
    )


def _review(command: str, label: str, binding: str = "") -> Action:
    return Action(
        f"review.{command}",
        "review",
        label,
        binding,
        Placement.SECONDARY if command == "expand" else Placement.PRIMARY,
        "review state",
        command=command,
        returns="stay",
        recovery={
            "expand": "Back",
            "changes": "Back",
            "filter_releases": "Clear filter",
        }.get(command, "Check submission"),
    )


def _instance(key: str, label: str, binding: str, view: str) -> Action:
    return Action(
        f"shell.{key}",
        "shell",
        label,
        binding,
        Placement.PRIMARY if key == "logs" else Placement.SECONDARY,
        "instance inventory" if key == "endpoints" else "instance",
        destination=view,
        returns="origin",
        recovery="Refresh instances",
    )


def _endpoint(key: str, label: str, binding: str) -> Action:
    return Action(
        f"endpoints.{key}",
        "endpoints",
        label,
        binding,
        Placement.SECONDARY,
        "managed endpoint",
        destination="picker" if key == "rebind" else "review",
        returns="origin",
        recovery="Refresh endpoints",
    )


def _entry(
    key: str,
    label: str,
    binding: str,
    view: str,
    *scopes: Workspace,
    row: bool = False,
    placement: Placement = Placement.SECONDARY,
) -> Action:
    return Action(
        f"shell.{key}",
        "shell",
        label,
        binding,
        placement,
        "selection" if row else "collection",
        destination=view,
        returns="origin",
        recovery="Refresh inventory",
        scopes=scopes,
    )


def _form(
    owner: str,
    key: str,
    label: str,
    binding: str,
    destination: str = "",
    *,
    primary: bool = False,
) -> Action:
    return Action(
        f"{owner}.{key}",
        owner,
        label,
        binding,
        Placement.PRIMARY if primary else Placement.SECONDARY,
        "form",
        destination=destination,
        command="" if destination else key,
        returns="origin" if destination else "stay",
        recovery="Check selection",
    )


def _import_mode(key: str, label: str) -> Action:
    return Action(
        f"import_gguf.{key.replace('-', '_')}",
        "import_gguf",
        label,
        "",
        Placement.SECONDARY,
        "import mode",
        command=key,
        recovery="Inspect local model paths",
    )


def _job_mode(
    key: str, label: str, binding: str = "", placement: Placement = Placement.SECONDARY
) -> Action:
    key = f"job_{key}"
    return Action(
        f"shell.{key}",
        "shell",
        label,
        binding,
        placement,
        "collection",
        command=key,
        recovery="Return to recent Jobs",
        scopes=(Workspace.JOBS,),
    )


IMPORT_MODES = (
    ("move", "Move"),
    ("copy", "Copy"),
    ("symlink", "Symlink"),
    ("hard-link", "Hard link"),
)

WORKSPACE_ACTIONS = (
    _entry(
        "profile_details",
        "Details",
        "i",
        "details",
        Workspace.PROFILES,
        row=True,
        placement=Placement.OVERFLOW,
    ),
    _entry(
        "profile_connect",
        "Connect",
        "",
        "connect",
        Workspace.PROFILES,
        row=True,
        placement=Placement.PRIMARY,
    ),
    _entry(
        "profile_cancel",
        "Cancel job…",
        "",
        "cancel",
        Workspace.PROFILES,
        row=True,
        placement=Placement.OVERFLOW,
    ),
    *(
        Action(
            f"shell.profile_{key}",
            "shell",
            label,
            "",
            Placement.PRIMARY,
            "selection",
            command=f"profile_{key}",
            scopes=(Workspace.PROFILES,),
        )
        for key, label in (
            ("access", "Check Docker access"),
            ("check", "Check submission"),
            ("outcome", "Check outcome"),
            ("changes", "Review changes"),
        )
    ),
    _entry("new", "New profile…", "n", "editor", Workspace.PROFILES),
    _entry("edit", "Edit", "u", "editor", Workspace.PROFILES, row=True),
    _entry("import", "Import profile…", "o", "portable", Workspace.PROFILES),
    _entry("export", "Export profile…", "x", "export", Workspace.PROFILES, row=True),
    _form("export", "confirm", "Export", "ctrl+s", primary=True),
    _form("export", "replace", "Replace file", "", primary=True),
    _entry("duplicate", "Duplicate…", "y", "duplicate", Workspace.PROFILES, row=True),
    _entry("remove", "Remove profile…", "delete", "remove", Workspace.PROFILES, row=True),
    _entry(
        "start",
        "Review start",
        "g",
        "review",
        Workspace.PROFILES,
        row=True,
        placement=Placement.PRIMARY,
    ),
    _entry(
        "preparation",
        "View job",
        "j",
        "job",
        Workspace.PROFILES,
        row=True,
        placement=Placement.PRIMARY,
    ),
    _form("details", "preview", "Launch preview", "v", primary=True),
    _form("job", "instance", "View instance", "v", "instance", primary=True),
    _form("instance", "verify", "Verify inference", "h", "review", primary=True),
    _form("instance", "logs", "Logs", "l", "logs"),
    _form("instance", "stop", "Stop…", "s", "review"),
    replace(_form("instance", "identity", "Launch identity", "i"), placement=Placement.OVERFLOW),
    replace(_form("instance", "connect", "Connect…", "c", "connect"), placement=Placement.OVERFLOW),
    replace(_form("instance", "monitor", "Monitor…", "z", "monitor"), placement=Placement.OVERFLOW),
    replace(
        _form("instance", "benchmark", "Benchmark…", "k", "benchmark"), placement=Placement.OVERFLOW
    ),
    _form("portable", "open", "Open draft", "ctrl+s", "editor", primary=True),
    _form("duplicate", "confirm", "Duplicate", "ctrl+s", primary=True),
    _form("remove", "confirm", "Remove profile", "ctrl+s", primary=True),
    _entry(
        "import_gguf",
        "Import model",
        "alt+i",
        "import_gguf",
        Workspace.MODELS,
        Workspace.PROFILES,
        placement=Placement.PRIMARY,
    ),
    _entry("acquire", "Download…", "w", "discover", Workspace.MODELS),
    _entry("variants", "Variants", "f", "artifacts", Workspace.MODELS, row=True),
    _entry("rename", "Rename…", "ctrl+u", "rename", Workspace.MODELS, row=True),
    _form("rename", "confirm", "Rename", "ctrl+s", primary=True),
    _form("editor", "save", "Save profile", "enter,ctrl+s", primary=True),
    _form("editor", "tuning", "More settings", "alt+t"),
    _form("editor", "model", "Model…", "f2", "picker"),
    _form("editor", "release", "Runtime…", "f3", "picker"),
    _form("editor", "device", "Device…", "f4", "picker"),
    _form("editor", "settings", "Settings…", "f5"),
    _form("editor", "preset", "Apply Compact", "f6"),
    _form("editor", "rank", "Compare variants…", "", "picker"),
    _form("editor", "projector", "Projector…", "f7", "picker"),
    _form("editor", "mtp", "MTP…", "f8", "picker"),
    _form("editor", "draft", "Draft model…", "f9", "picker"),
    _form("editor", "reset", "Reset options…", ""),
    _form("editor", "import_gguf", "Import model", "alt+i", "import_gguf"),
    _form("editor", "install", "Install runtime…", "ctrl+t", "bundle"),
    *(_import_mode(key, label) for key, label in IMPORT_MODES),
    *(
        _form(
            "import_gguf",
            f"approve_{key.replace('-', '_')}",
            f"{label} model",
            "",
            primary=key != "move",
        )
        for key, label in IMPORT_MODES
    ),
    _form("import_gguf", "details", "Details", "s", "details"),
    _form("import_gguf", "done", "Done", "", primary=True),
    _form("import_gguf", "model", "View model", "v", "artifacts"),
    _form(
        "import_gguf", "inspect_models", "Inspect Models", "alt+v", "receipt_models", primary=True
    ),
    _form("receipt_models", "inspect", "Inspect model", "enter", "artifacts", primary=True),
    Action(
        "import_gguf.use_model",
        "import_gguf",
        "Use this model",
        "u",
        Placement.PRIMARY,
        "form",
        destination="editor",
        returns="resume draft",
        recovery="Check selection",
    ),
    _form("import_gguf", "job", "View job", "j", "job"),
    _open("cancel", "Cancel job…", "c", Placement.OVERFLOW, "import_gguf"),
    _form("import_gguf", "check", "Check submission", "ctrl+k", primary=True),
    _form("discover", "scan", "Inspect", "ctrl+s", primary=True),
    _form("discover", "download", "Review download…", "ctrl+d", "review"),
    _form("discover", "pin", "Save projector pin", "ctrl+k"),
    _form("artifacts", "select", "Choose variant…", "v", "picker", primary=True),
    _form("artifacts", "new", "New profile…", "n", "editor"),
    _form("artifacts", "check", "Verify files", "f"),
    _form("artifacts", "repair", "Review repair…", "e", "discover"),
    _entry("packaged", "Build a runtime", "", "runtimes", Workspace.PROFILES),
    _entry("install", "Install runtime…", "t", "bundle", Workspace.PROFILES),
    _form("review", "runtime_advanced", "Advanced runtime actions…", "", "versions"),
    _form("review", "install", "Register bundle…", "t", "bundle"),
    Action(
        "review.use_runtime",
        "review",
        "Use this runtime",
        "",
        Placement.PRIMARY,
        "form",
        destination="editor",
        returns="resume draft",
        recovery="Check selection",
    ),
    _form("review", "diagnostics", "Diagnostics", "d", "diagnostics"),
    _form("review", "quit", "Quit", "ctrl+q", "quit"),
    _form("bundle", "register", "Review bundle…", "ctrl+s", "review", primary=True),
    _form("versions", "select", "Choose version…", "v", "picker"),
    _form("versions", "install", "Install…", "i", "review", primary=True),
    _form("versions", "build", "Build only…", "b", "review"),
    _form("versions", "build_verify", "Build and verify…", "g", "review"),
    _form("versions", "verify", "Verify image…", "y", "review"),
    _form("versions", "compare", "Compare", "c"),
    _entry(
        "benchmark",
        "Benchmark…",
        "k",
        "benchmark",
        Workspace.PROFILES,
        Workspace.INSTANCES,
        row=True,
        placement=Placement.OVERFLOW,
    ),
    _entry(
        "verify",
        "Verify inference…",
        "h",
        "review",
        Workspace.INSTANCES,
        row=True,
        placement=Placement.OVERFLOW,
    ),
    _entry(
        "monitor",
        "Monitor…",
        "z",
        "monitor",
        Workspace.INSTANCES,
        row=True,
        placement=Placement.OVERFLOW,
    ),
    _job_mode("recent", "Back", "escape", Placement.BACK),
    _job_mode("attention", "Needs attention", "ctrl+a"),
    _job_mode("history", "Search retained history"),
    _job_mode("lookup", "Find CLI receipt…", "ctrl+l", Placement.OVERFLOW),
    _job_mode("query", "Search", "ctrl+f", Placement.PRIMARY),
    _job_mode("check", "Check submission", "ctrl+k", Placement.PRIMARY),
    replace(
        _job_mode("inspect_models", "Inspect Models", "alt+v", Placement.PRIMARY),
        command="",
        destination="receipt_models",
        returns="origin",
    ),
    _job_mode("previous", "Previous page", "ctrl+left", Placement.OVERFLOW),
    _job_mode("next", "Next page", "ctrl+right"),
    _job_mode("acknowledge", "Dismiss result", placement=Placement.OVERFLOW),
    _job_mode("abandon", "Abandon absent attempt", placement=Placement.OVERFLOW),
    _entry("results", "Results…", "ctrl+t", "results", Workspace.JOBS),
    _entry("manage", "Manage resources…", "ctrl+g", "manage", Workspace.JOBS),
    _form("manage", "review", "Review selection…", "ctrl+s", "review", primary=True),
    _form("job", "results", "Results…", "t", "results", primary=True),
    _form("benchmark", "run", "Review benchmark…", "ctrl+s", "review", primary=True),
    _form("benchmark", "install", "Review tool install…", "ctrl+t", "review"),
    _form("results", "select", "Choose report…", "f2", "picker"),
    _form("results", "export", "Export report", "ctrl+s", primary=True),
)


def _storage_recovery(
    command: str,
    label: str,
    binding: str,
    *,
    destination: str = "",
    placement: Placement = Placement.PRIMARY,
) -> Action:
    return Action(
        f"storage.{command}",
        "storage",
        label,
        binding,
        placement,
        "storage recovery",
        destination=destination,
        command=command,
        returns="enter launcher" if destination == "profiles" else "stay",
        recovery="Inspect storage again",
    )


STORAGE_ACTIONS = (
    Action(
        "storage.cancel",
        "storage",
        "Cancel",
        "escape",
        Placement.BACK,
        "setup or recovery",
        command="cancel",
        returns="exit",
        recovery="Reopen launcher",
    ),
    Action(
        "storage.initialize",
        "storage",
        "Initialize",
        "ctrl+s",
        Placement.PRIMARY,
        "first run",
        destination="profiles",
        returns="enter launcher",
        recovery="Check storage and retry",
    ),
    Action(
        "storage.edit",
        "storage",
        "Edit path",
        "f2",
        Placement.OVERFLOW,
        "first run",
        command="edit",
        recovery="Edit the data path",
    ),
    Action(
        "storage.reset",
        "storage",
        "Reset path",
        "ctrl+r",
        Placement.OVERFLOW,
        "first run",
        command="reset",
        recovery="Restore proposed path",
    ),
    _storage_recovery("inspect", "Inspect storage", "alt+i"),
    _storage_recovery("review", "Review save", "ctrl+d"),
    _storage_recovery("save-registered", "Save location", "ctrl+w"),
    _storage_recovery("continue", "Continue to Profiles", "ctrl+n", destination="profiles"),
    _storage_recovery("session", "Session only", "ctrl+u", destination="profiles"),
    _storage_recovery("recheck", "Recheck", "r", placement=Placement.SECONDARY),
    _storage_recovery("back", "Back", "ctrl+b", placement=Placement.BACK),
    _open("more", "More", "ctrl+o", Placement.MORE, "storage"),
    _open("help", "Help", "ctrl+p,question_mark", Placement.HINT, "storage"),
    _open("quit", "Quit…", "ctrl+q", Placement.OVERFLOW, "storage"),
)

ACTIONS = (
    *STORAGE_ACTIONS,
    *(_tab(scope) for scope in Workspace),
    *(_back(dialog) for dialog in DIALOGS),
    _open("details", "Details", "enter", Placement.PRIMARY),
    _open("job", "Open job", "enter", Placement.PRIMARY),
    _instance("logs", "Logs", "enter", "logs"),
    *WORKSPACE_ACTIONS,
    Action(
        "shell.prepare",
        "shell",
        "Prepare…",
        "p",
        Placement.PRIMARY,
        "preparable profile",
        destination="review",
        returns="origin",
        recovery="Refresh profiles",
    ),
    Action(
        "picker.choose",
        "picker",
        "Choose",
        "enter",
        Placement.PRIMARY,
        "exact resource",
        destination="review",
        returns="origin",
        recovery="Refresh resources",
    ),
    _authenticate("shell"),
    _instance("instance_details", "Details", "i", "instance"),
    _instance("stop", "Stop…", "s", "review"),
    _instance("connect", "Connect…", "c", "connect"),
    _instance("endpoints", "Manage endpoints", "e", "endpoints"),
    _open("filter", "Filter", "/", Placement.SECONDARY),
    _open("diagnostics", "Diagnostics", "d", Placement.OVERFLOW),
    _open("more", "More", "ctrl+o", Placement.MORE),
    _open("quit", "Quit…", "ctrl+q", Placement.OVERFLOW),
    *(
        _open("quit", "Quit…", "ctrl+q", Placement.OVERFLOW, owner)
        for owner in ("editor", "import_gguf", "job")
    ),
    _open("help", "Help", "question_mark,ctrl+p", Placement.HINT),
    _open("help", "Help", "question_mark,ctrl+p", Placement.HINT, "filter"),
    _refresh("shell"),
    Action("logs.pause", "logs", "Pause", "p", Placement.PRIMARY, "reader state", command="pause"),
    Action(
        "logs.follow", "logs", "Follow", "f", Placement.PRIMARY, "reader state", command="follow"
    ),
    Action(
        "connect.pi",
        "connect",
        "Review Pi setup",
        "p",
        Placement.PRIMARY,
        "live connection",
        destination="review",
        returns="origin",
        recovery="Inspect connection",
    ),
    Action(
        "connect.examples",
        "connect",
        "Examples",
        "e",
        Placement.SECONDARY,
        "live connection",
        command="examples",
    ),
    _endpoint("release", "Release endpoint…", "l"),
    _endpoint("rebind", "Rebind…", "b"),
    _endpoint("reconcile", "Reconcile…", "e"),
    Action(
        "job.check_access",
        "job",
        "Check session access",
        "k",
        Placement.PRIMARY,
        "eligible job",
        command="check_access",
        recovery="Inspect job",
    ),
    Action(
        "job.run_here",
        "job",
        "Run in this session",
        "x",
        Placement.PRIMARY,
        "eligible job",
        command="run_here",
        recovery="Inspect job",
    ),
    Action("job.steps", "job", "Steps", "s", Placement.SECONDARY, "eligible job", command="steps"),
    Action(
        "job.resume_queued",
        "job",
        "Resume queued job",
        "u",
        Placement.SECONDARY,
        "eligible job",
        command="resume_queued",
        recovery="Inspect job",
    ),
    Action(
        "job.reauthenticate",
        "job",
        "Authenticate Docker",
        "g",
        Placement.PRIMARY,
        "eligible job",
        command="reauthenticate",
        recovery="Inspect job",
    ),
    Action(
        "job.retry_failed",
        "job",
        "Review failed…",
        "f",
        Placement.SECONDARY,
        "eligible job",
        destination="review",
        returns="origin",
        recovery="Inspect job",
    ),
    _open("reconcile", "Reconcile…", "e", Placement.OVERFLOW, "job"),
    _open("cancel", "Cancel job…", "c", Placement.OVERFLOW, "job"),
    _review("prepare", "Approve preparation"),
    _review("build", "Approve build"),
    _review("prepare_build", "Review build…"),
    _review("filter_releases", "Filter", "/"),
    _review("build_verify", "Build and verify"),
    _review("verify_image", "Verify image"),
    _review("register_bundle", "Register bundle"),
    _review("download", "Download files"),
    _review("start", "Start instance"),
    _review("verify", "Verify inference"),
    _review("benchmark", "Run benchmark"),
    _review("install_tool", "Install tool"),
    _review("cleanup", "Remove selected items"),
    _review("stop", "Stop instance"),
    _review("pi", "Configure Pi"),
    _review("release", "Release endpoint"),
    _review("rebind", "Rebind endpoint"),
    _review("reconcile", "Reconcile endpoint"),
    _review("retry", "Retry failed steps"),
    _review("check", "Check submission", "k"),
    _review("expand", "Details", "s"),
    _review("changes", "View changes", "v"),
    Action(
        "review.review_start",
        "review",
        "Review start",
        "g",
        Placement.PRIMARY,
        "review state",
        destination="review",
        returns="origin",
    ),
    Action(
        "review.instance",
        "review",
        "View instance",
        "v",
        Placement.PRIMARY,
        "review state",
        destination="instance",
        returns="origin",
    ),
    Action(
        "review.installation",
        "review",
        "View installation",
        "i",
        Placement.PRIMARY,
        "review state",
        destination="details",
        returns="origin",
    ),
    Action(
        "review.outcome",
        "review",
        "Check outcome…",
        "e",
        Placement.PRIMARY,
        "eligible job",
        destination="reconcile",
        returns="origin",
    ),
    _open("job", "View job", "j", Placement.PRIMARY, "review"),
    _open("cancel", "Cancel job…", "c", Placement.OVERFLOW, "review"),
    *(_open("more", "More", "ctrl+o", Placement.MORE, owner) for owner in INSPECTIONS),
    *(_authenticate(owner) for owner in INSPECTIONS),
    _authenticate("details"),
    *(
        _open("help", "Help", "question_mark,ctrl+p", Placement.HINT, owner)
        for owner in INSPECTIONS
    ),
    *(_refresh(owner) for owner in INSPECTIONS),
    Action(
        "cancel.confirm",
        "cancel",
        "Cancel job",
        "",
        Placement.PRIMARY,
        "dialog",
        command="cancel",
        returns="origin",
        recovery="Inspect job",
    ),
    Action(
        "discard.confirm",
        "discard",
        "Discard edits",
        "",
        Placement.PRIMARY,
        "dialog",
        command="discard",
        returns="origin",
        recovery="Open Profiles",
    ),
    Action(
        "reconcile.confirm",
        "reconcile",
        "Reconcile",
        "",
        Placement.PRIMARY,
        "dialog",
        command="reconcile",
        returns="origin",
        recovery="Inspect job",
    ),
    Action(
        "filter.apply",
        "filter",
        "Apply",
        "enter",
        Placement.PRIMARY,
        "dialog",
        command="apply",
        returns="origin",
        recovery="Clear filter",
    ),
    Action(
        "quit.confirm",
        "quit",
        "Quit launcher",
        "",
        Placement.PRIMARY,
        "dialog",
        command="exit",
        returns="exit",
        recovery="Reopen launcher",
    ),
    Action(
        "guard.quit",
        "guard",
        "Quit…",
        "ctrl+q",
        Placement.PRIMARY,
        "resize",
        destination="quit",
        returns="origin",
    ),
)


def owned(owner: str) -> tuple[Action, ...]:
    return tuple(item for item in ACTIONS if item.owner == owner)


def lookup(identifier: str) -> Action:
    return next(item for item in ACTIONS if item.id == identifier)


type Edge = tuple[str, str, str]

_CONDITIONAL_ROUTES = (("editor", "editor.back", "discard"),)


def _sources(item: Action) -> tuple[str, ...]:
    if item.scopes:
        return item.scopes
    if item.id == "shell.job":
        return (Workspace.JOBS,)
    if item.id == "shell.prepare":
        return (Workspace.PROFILES,)
    if item.context in ("instance", "instance inventory"):
        return (Workspace.INSTANCES,)
    return ROOTS if item.owner == "shell" else (item.owner,)


def edges(actions: tuple[Action, ...] = ACTIONS) -> tuple[Edge, ...]:
    """Expand shared ownership and explicit handoff returns, including resize coverage."""
    routes = [
        (source, item.id, item.destination)
        for item in actions
        if item.destination
        for source in _sources(item)
    ]
    result = set(routes)
    if any(item.id == "discard.confirm" for item in actions):
        result.update(_CONDITIONAL_ROUTES)
        result.add(("discard", "discard.back", "editor"))
        result.update(
            ("discard", "discard.confirm", source) for source, _, view in routes if view == "editor"
        )
    resumed = {item.id for item in actions if item.returns == "resume draft"}
    for item in actions:
        if item.command and item.returns == "origin":
            for origin, route, view in routes:
                if view != item.owner or route in resumed:
                    continue
                result.add((view, item.id, origin))
    for view in ("storage", *ROOTS, *DIALOGS):
        result.update(((view, "resize", "guard"), ("guard", "restore", view)))
    return tuple(sorted(result))


def _destination(item: Action) -> Action:
    owner = item.owner
    if owner in INSPECTIONS and item.destination == "more":
        return lookup(f"{owner}.more")
    if item.placement == Placement.TAB and item.destination in ROOTS:
        return _tab(Workspace(item.destination))
    if owner == "guard":
        return lookup("guard.quit")
    if item.id in (
        "shell.logs",
        "shell.instance_details",
        "shell.stop",
        "shell.connect",
        "shell.endpoints",
        "connect.pi",
        "endpoints.rebind",
        "endpoints.release",
        "endpoints.reconcile",
        "review.review_start",
        "review.instance",
        "review.outcome",
        "review.installation",
    ):
        return lookup(item.id)
    if owner == "picker" and item.destination == "review":
        return lookup("picker.choose")
    if item.destination == "review" and owner in ("shell", "job"):
        return lookup("shell.prepare" if owner == "shell" else "job.retry_failed")
    allowed = {
        **dict.fromkeys(INSPECTIONS, ("help",)),
        "shell": SHELL_DIALOGS,
        "editor": ("help", "quit"),
        "import_gguf": ("help", "quit", "cancel"),
        "filter": ("help",),
        "job": ("help", "quit", "cancel", "reconcile"),
        "review": ("help", "job", "cancel"),
    }
    if item.destination not in allowed.get(owner, ()) or item.placement == Placement.BACK:
        raise ValueError(f"Invalid destination: {item.id}")
    return _open(item.destination, item.label, item.binding, item.placement, owner)


def _validate_route(item: Action) -> None:
    owner = item.owner
    if owner == "storage":
        if item not in STORAGE_ACTIONS:
            raise ValueError(f"Invalid startup action: {item.id}")
        return
    if owner not in ("shell", *DIALOGS, "guard") or not re.fullmatch(
        rf"{owner}\.[a-z][a-z0-9_]*", item.id
    ):
        raise ValueError(f"Invalid owner: {item.id}")
    if bool(item.command) == bool(item.destination):
        raise ValueError(f"Expected one command or destination: {item.id}")
    if item.context in ("collection", "selection", "form", "import mode"):
        if item not in WORKSPACE_ACTIONS:
            raise ValueError(f"Invalid workspace action: {item.id}")
        return
    if item.destination:
        expected = _destination(item)
    elif item.command == "back" and owner in DIALOGS:
        expected = _back(owner)
    elif item.command == "refresh" and owner in ("shell", *INSPECTIONS):
        expected = _refresh(owner)
    elif item.command == "authenticate" and owner in ("shell", "details", *INSPECTIONS):
        expected = _authenticate(owner)
    elif owner == "review" and item.command in (
        "prepare",
        "build",
        "prepare_build",
        "verify_image",
        "build_verify",
        "register_bundle",
        "download",
        "start",
        "verify",
        "benchmark",
        "install_tool",
        "cleanup",
        "stop",
        "pi",
        "release",
        "rebind",
        "reconcile",
        "retry",
        "check",
        "filter_releases",
        "expand",
        "changes",
    ):
        expected = lookup(f"review.{item.command}")
    elif owner == "connect" and item.command == "examples":
        expected = lookup("connect.examples")
    elif owner == "logs" and item.command in ("pause", "follow"):
        expected = lookup(f"logs.{item.command}")
    else:
        commands = {
            "apply": ("filter.apply", "dialog", "origin"),
            "exit": ("quit.confirm", "dialog", "exit"),
            **{decision: (f"{decision}.confirm", "dialog", "origin") for decision in DECISIONS},
            **{
                key: (f"job.{key}", "eligible job", "stay")
                for key in ("steps", "check_access", "run_here", "resume_queued", "reauthenticate")
            },
        }
        if commands.get(item.command) != (item.id, item.context, item.returns):
            raise ValueError(f"Invalid command or return: {item.id}")
        return
    if item != expected:
        raise ValueError(f"Invalid context, command or return: {item.id}")


def validate(actions: tuple[Action, ...] = ACTIONS) -> None:
    """Reject invalid declarations before generation or dispatch."""
    ids: set[str] = set()
    shortcuts: dict[tuple[str, str], str] = {}
    for item in actions:
        _validate_route(item)
        if item.id in ids or not item.label.strip() or not item.recovery.strip():
            raise ValueError(f"Duplicate or incomplete action: {item.id}")
        ids.add(item.id)
        for key in item.keys:
            key_name = {"?": "question_mark", "/": "slash"}.get(key, key)
            previous = shortcuts.get((item.owner, key_name))
            if previous and not (
                (
                    key_name == "enter"
                    and {previous, item.id} <= {"shell.details", "shell.job", "shell.logs"}
                )
                or (
                    key_name == "i"
                    and {previous, item.id} == {"shell.profile_details", "shell.instance_details"}
                )
                or (
                    key_name == "v" and {previous, item.id} == {"review.changes", "review.instance"}
                )
            ):
                raise ValueError(f"Duplicate binding: {key}")
            shortcuts[item.owner, key_name] = item.id
    for dialog in DIALOGS:
        if f"{dialog}.back" not in ids:
            raise ValueError(f"Missing safe exit: {dialog}")
    # Only forward routes can establish reachability, never a guard restore or Back.
    reachable = {"storage", "profiles"}
    while True:
        destinations = {
            item.destination
            for item in actions
            if item.destination and reachable.intersection(_sources(item))
        }
        destinations.update(
            target
            for source, key, target in _CONDITIONAL_ROUTES
            if source in reachable and key in ids
        )
        if destinations <= reachable:
            break
        reachable.update(destinations)
    if missing := {*ROOTS, *DIALOGS} - reachable:
        raise ValueError(f"Unreachable views: {missing}")
    if missing := {item.id for item in ACTIONS} - ids:
        raise ValueError(f"Missing actions: {missing}")
