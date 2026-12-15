"""Navigation policy and graph data. Textual owns the live screen stack."""

import re
from dataclasses import dataclass
from enum import StrEnum

from llm_recipes.application.contracts import Workspace

ROOTS = tuple(scope.value for scope in Workspace)
DIALOGS = ("details", "filter", "help", "more", "quit")
VIEWS = (*ROOTS, *DIALOGS, "guard")


class Placement(StrEnum):
    TAB = "tab"
    BACK = "back"
    PRIMARY = "primary"
    SECONDARY = "secondary"
    MORE = "more"
    OVERFLOW = "overflow"
    HINT = "hint"
    HELP = "help"


@dataclass(frozen=True, slots=True)
class Context:
    owner: str
    row_reason: str = ""
    blocked: bool = False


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

    def availability(self, current: Context) -> bool | None:
        if self.owner != current.owner:
            return False
        return None if self.reason(current) else True

    def reason(self, current: Context) -> str:
        if current.blocked and self.placement != Placement.BACK:
            return "Resize to continue"
        return current.row_reason if self.context == "row" else ""


def _tab(scope: Workspace, number: int) -> Action:
    return Action(
        f"shell.{scope}",
        "shell",
        scope.title(),
        f"alt+{number}",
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
        "Back",
        "escape",
        Placement.BACK,
        "dialog",
        command="back",
        returns="origin",
        recovery="Restore focus",
    )


def _open(view: str, label: str, binding: str, placement: Placement) -> Action:
    context = "row" if view == "details" else "workspace"
    return Action(
        f"shell.{view}",
        "shell",
        label,
        binding,
        placement,
        context,
        destination=view,
        returns="origin",
    )


ACTIONS = (
    *(_tab(scope, number) for number, scope in enumerate(Workspace, 1)),
    _open("details", "Details", "enter", Placement.PRIMARY),
    _open("filter", "Filter…", "/", Placement.SECONDARY),
    _open("more", "More…", "m", Placement.MORE),
    _open("quit", "Quit…", "ctrl+q", Placement.OVERFLOW),
    _open("help", "? Help", "question_mark,ctrl+p", Placement.HINT),
    Action(
        "shell.refresh",
        "shell",
        "Refresh",
        "r",
        Placement.HELP,
        "workspace",
        command="refresh",
        recovery="Retry refresh",
    ),
    *(_back(dialog) for dialog in DIALOGS),
    Action(
        "filter.apply",
        "filter",
        "Apply filter",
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
        "Quit",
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


def edges(actions: tuple[Action, ...] = ACTIONS) -> tuple[Edge, ...]:
    """Expand shared ownership and explicit handoff returns, including resize coverage."""
    routes = [
        (source, item.id, item.destination)
        for item in actions
        if item.destination
        for source in (ROOTS if item.owner == "shell" else (item.owner,))
    ]
    result = list(routes)
    for item in actions:
        if item.command and item.returns == "origin":
            result.extend(
                (item.owner, item.id, origin) for origin, _, view in routes if view == item.owner
            )
    for view in (*ROOTS, *DIALOGS):
        result.extend(((view, "resize", "guard"), ("guard", "restore", view)))
    return tuple(sorted(result))


def _validate_route(item: Action) -> None:
    owner = item.owner
    if owner not in ("shell", *DIALOGS, "guard") or not re.fullmatch(
        rf"{owner}\.[a-z][a-z0-9_]*", item.id
    ):
        raise ValueError(f"Invalid owner: {item.id}")
    expected = "dialog" if owner in DIALOGS else "resize" if owner == "guard" else "workspace"
    if item.context != ("row" if item.destination == "details" else expected):
        raise ValueError(f"Invalid context: {item.id}")
    if bool(item.command) == bool(item.destination):
        raise ValueError(f"Expected one command or destination: {item.id}")
    if item.destination:
        tab = item.placement == Placement.TAB
        if (
            owner not in ("shell", "guard")
            or item.placement == Placement.BACK
            or item.destination not in (ROOTS if tab else DIALOGS)
            or item.id != f"{owner}.{item.destination}"
        ):
            raise ValueError(f"Invalid destination: {item.id}")
        if item.returns != ("retain selection" if tab else "origin"):
            raise ValueError(f"Invalid handoff: {item.id}")
    elif item.command == "back":
        if owner not in DIALOGS or item != _back(owner):
            raise ValueError(f"Invalid safe exit: {item.id}")
    else:
        commands = {
            "refresh": ("shell.refresh", "stay"),
            "apply": ("filter.apply", "origin"),
            "exit": ("quit.confirm", "exit"),
        }
        if commands.get(item.command) != (item.id, item.returns):
            raise ValueError(f"Invalid command or return: {item.id}")


def validate(actions: tuple[Action, ...] = ACTIONS) -> None:
    """Reject invalid declarations before generation or dispatch."""
    ids: set[str] = set()
    shortcuts: set[tuple[str, str]] = set()
    for item in actions:
        _validate_route(item)
        if item.id in ids or not item.label.strip() or not item.recovery.strip():
            raise ValueError(f"Duplicate or incomplete action: {item.id}")
        ids.add(item.id)
        for key in item.binding.split(",") if item.binding else ():
            key_name = {"?": "question_mark", "/": "slash"}.get(key, key)
            if (item.owner, key_name) in shortcuts:
                raise ValueError(f"Duplicate binding: {key}")
            shortcuts.add((item.owner, key_name))
    for dialog in DIALOGS:
        if f"{dialog}.back" not in ids:
            raise ValueError(f"Missing safe exit: {dialog}")
    # A guard restore must not make an otherwise unreachable view look reachable.
    reachable = {destination for source, _, destination in edges(actions) if source == "profiles"}
    if reachable != set(VIEWS):
        raise ValueError(f"Unreachable views: {set(VIEWS) - reachable}")
    required = {"guard.quit", "quit.confirm", "filter.apply", "shell.refresh"}
    if not required <= ids:
        raise ValueError(f"Missing commands: {required - ids}")
