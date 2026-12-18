"""Render HTML and plain text from the same single-cell terminal rows."""

from dataclasses import dataclass
from html import escape
from unicodedata import combining, east_asian_width

TABS = ("Profiles", "Models", "Runtimes", "Instances", "Jobs")


@dataclass(frozen=True)
class Line:
    label: str
    value: str = ""
    tone: str = ""
    focus: bool = False
    column: int = 0


@dataclass(frozen=True)
class Panel:
    title: str
    rows: tuple[Line | str, ...]
    tone: str = "caption"


@dataclass(frozen=True)
class Sheet:
    key: str
    group: str
    title: str
    tab: str
    target: str
    state: str
    tone: str
    panels: tuple[Panel, ...]
    hint: str
    actions: str
    note: str
    related: str = ""
    stacked: bool = False
    root: bool = False
    overlay: bool = False
    editing: bool = False


@dataclass(frozen=True)
class Run:
    plain: str
    html: str


def surface(content: Run, role: str) -> Run:
    return Run(content.plain, f'<span class="{escape(role)}">{content.html}</span>')


def text(value: str, role: str = "") -> Run:
    if any(not c.isprintable() or combining(c) or east_asian_width(c) in "WF" for c in value):
        raise ValueError(f"Expected single-cell characters: {value!r}")
    content = Run(value, escape(value))
    return surface(content, role) if role else content


def concat(*parts: Run) -> Run:
    return Run("".join(p.plain for p in parts), "".join(p.html for p in parts))


def space(width: int) -> Run:
    if width < 0:
        raise ValueError(f"Horizontal overflow by {-width} columns")
    return Run(" " * width, " " * width)


def pad(content: Run, width: int, center: bool = False) -> Run:
    remaining = width - len(content.plain)
    if remaining < 0:
        raise ValueError(f"Horizontal overflow in {width} columns: {content.plain!r}")
    left = remaining // 2 if center else 0
    return concat(space(left), content, space(remaining - left))


def fill(left: Run, right: Run, width: int) -> Run:
    if len(left.plain) + len(right.plain) >= width:
        raise ValueError(f"Horizontal overflow in {width} columns: {left.plain!r} {right.plain!r}")
    return concat(pad(left, width - len(right.plain)), right)


def focused(content: Run, role: str = "") -> Run:
    # The monochrome pointer occupies the reserved first cell, not an extra column.
    marked = surface(content, ("focus " + role).strip())
    return Run(">" + content.plain[1:], marked.html)


def render_line(item: Line | str, width: int) -> Run:
    if isinstance(item, str):
        item = Line(item)
    left = text(item.label, "label" if item.column else "")
    right = text(item.value, item.tone)
    if item.column:
        content = pad(concat(pad(left, item.column), right), width - 4)
    elif item.value:
        content = fill(left, right, width - 4)
    else:
        content = pad(text(item.label, item.tone), width - 4)
    row = concat(space(2), content, space(2))
    return focused(row) if item.focus else row


def render_panel(block: Panel, width: int, roomy: bool, spaced: bool) -> list[Run]:
    blank = space(width)
    rows = [blank] if roomy else []
    rows.append(render_line(Line(block.title, tone=block.tone), width))
    rows.append(blank)
    for index, line in enumerate(block.rows):
        if spaced and index:
            rows.append(blank)
        rows.append(render_line(line, width))
    if roomy:
        rows.append(blank)
    return [surface(row, "panel") for row in rows]


def body(sheet: Sheet, width: int, height: int) -> list[Run]:
    panels = sheet.panels
    if len(panels) == 2 and width >= 110 and not sheet.stacked:
        gap = 4 if width >= 145 else 3
        panel_width = (width - gap) // 2
        panes = [render_panel(p, panel_width, True, True) for p in panels]
        depth = max(map(len, panes))
        for pane in panes:
            pane.extend([surface(space(panel_width), "panel")] * (depth - len(pane)))
        lines = [concat(a, space(gap), b) for a, b in zip(*panes, strict=True)]
    else:
        gap = 2 if height >= 22 else 1
        count = sum(2 + len(p.rows) for p in panels) + gap * (len(panels) - 1)
        outer = len(panels) * 2
        roomy = count + outer <= height
        spaced = count + outer + sum(len(p.rows) - 1 for p in panels) <= height and all(
            "" not in p.rows for p in panels
        )
        lines = []
        for block in panels:
            if lines:
                lines.extend([space(0)] * gap)
            lines.extend(render_panel(block, min(width, 94), roomy, spaced))
    if len(lines) > height:
        raise ValueError(f"Vertical overflow: {len(lines)} rows for {height} available")
    blank = space(width)
    # Keep the top edge stable when progress or a blocker replaces the review.
    top = min((height - len(lines)) // 2, 1)
    return (
        [blank] * top
        + [pad(line, width, True) for line in lines]
        + [blank] * (height - top - len(lines))
    )


def controls(sheet: Sheet, width: int) -> Run:
    actions = sheet.actions.split("|")
    if not sheet.root and not sheet.overlay:
        actions.insert(0, "Esc Back")
    if not sheet.overlay:
        actions.extend(["Ctrl+O More", "Ctrl+P Help" if sheet.editing else "? Help"])
    buttons = []
    for action in actions:
        key, label = action.lstrip("!^").split(" ", 1)
        button = concat(space(1), text(key, "key"), text(" " + label + " "))
        role = "primary" if "!" in action[:2] else ""
        if "^" in action[:2]:
            button = focused(button, role)
        elif role:
            button = surface(button, role)
        buttons.append(button)
    remaining = width - sum(len(button.plain) for button in buttons)
    gap = min(2, remaining // max(len(buttons) - 1, 1))
    strip = buttons[0]
    for button in buttons[1:]:
        strip = concat(strip, space(gap), button)
    return pad(strip, width)


def render(sheet: Sheet, columns: int, height: int) -> Run:
    """Reject overflow, ambiguous focus or competing primary commands before export."""
    try:
        width = columns - 2 * {80: 2, 120: 4, 160: 8}[columns]
        if sheet.tab not in TABS:
            raise ValueError(f"Unknown workspace: {sheet.tab}")
        strip = concat(
            *(text(f"  {tab}  ", "current" if tab == sheet.tab else "tab") for tab in TABS)
        )
        nav = fill(strip, text("Alt 1\u20135 ", "quiet"), width)
        title = fill(
            text(" " + sheet.target, "title"),
            text(" " + sheet.state + " ", "badge " + sheet.tone),
            width,
        )
        rows = [space(columns) if sheet.overlay else surface(pad(nav, columns, True), "bar")]
        rows.append(space(columns))
        if height == 45:
            rows.append(space(columns))
        rows.extend([pad(title, columns, True), space(columns)])
        rows.extend(pad(line, columns, True) for line in body(sheet, width, height - len(rows) - 3))
        rows.extend(
            [
                space(columns),
                pad(pad(text(" " + sheet.hint, "hint"), width), columns, True),
                surface(pad(controls(sheet, width), columns, True), "bar"),
            ]
        )
        markup = "\n".join(r.html for r in rows)
        if markup.count('class="focus') != 1:
            raise ValueError("Expected exactly one focus indicator")
        if markup.count('primary"') > 1:
            raise ValueError("Competing primary commands")
    except ValueError as exc:
        raise ValueError(f"{sheet.key} at {columns} columns: {exc}") from exc
    return Run("\n".join(r.plain for r in rows), markup)
