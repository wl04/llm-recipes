"""Measure painted cells, independently of the preview's layout calculations."""

import re
from collections.abc import Iterable

from rich.cells import cell_len
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Input

from scripts.ui_preview.contract import Box, Contract, Span

FIXTURES = {
    "W01": "Desk prepared, Code needs an image. Synthetic saved profiles; no submission.",
    "B00": "Empty initialized store. Hardware and available space are fixture-dependent.",
    "B01": "Filter rad. One packaged Radiance match. Enter in the filter returns to the list.",
    "B02": "Uncached Radiance on daemon-a. Unknown free space. Build from the selected release.",
    "B03": "Read-only inputs for that release in the build pane. No build action in Details.",
    "B07": "Radiance pinned pull held at the CPU boundary. Worker outside the launcher session.",
    "B08": "Same receipt after the worker finishes on daemon-a. The built release stays selected.",
    "X12C": "Clean Quit from Profiles. No edits or unfinished jobs.",
    "X12": "Quit with an import of /lab/Atlas Desk.gguf running in the fixture store. No edits.",
    "X13": "Unsaved profile name and the same running job. Stay restores the editor.",
    "X04N": "New path /lab/models, simulated ext4 with 256 GiB available. No filesystem writes.",
}


def panel_boxes(rows: list[str]) -> list[Box]:
    """Join identical horizontal paint runs only on immediately adjacent rows."""
    boxes: list[Box] = []
    previous: dict[tuple[int, int], int] = {}
    for y, row in enumerate(rows):
        current = {}
        for match in re.finditer("#+", row):
            x, end = match.span()
            if match.span() in previous:
                index = previous[match.span()]
                _, top, width, height = boxes[index]
                boxes[index] = (x, top, width, height + 1)
            else:
                index = len(boxes)
                boxes.append((x, y, end - x, 1))
            current[match.span()] = index
        previous = current
    return boxes


def measure(
    screen: Screen[object],
    runs: Iterable[tuple[int, int, str]],
    palette: dict[str, str],
    *,
    mono: bool,
) -> Contract:
    """Recover surfaces and semantic highlights from a settled mounted screen."""
    width, height = screen.size
    rows = [[" "] * width for _ in range(height)]
    for start, y, text in runs:
        x = start
        for char in text:
            cells = cell_len(char)
            if cells and x < width:
                rows[y][x] = char
            x += cells
    last = max(y for y, row in enumerate(rows) if "".join(row).strip())
    roles: dict[str, list[Span]] = {}
    panels = []
    fills = {palette[name]: name for name in ("panel", "focus", "tab", "bar", "accent", "bg")}
    for y, row in enumerate(rows):
        backgrounds = []
        captions = []
        titles = []
        emphasis = []
        bold = []
        for x in range(width):
            style = screen.get_style_at(x, y)
            # OptionList renders the highlighted prompt in bold without a reverse flag.
            option = mono and "option" in style.meta and style.bold
            emphasis.append(bool(style.underline or style.reverse or option))
            bold.append(bool(style.bold))
            fg, bg = style.color, style.bgcolor
            if style.reverse:
                fg, bg = bg, fg
            ink = fg.get_truecolor().hex if fg and not fg.is_default else None
            fill = fills.get(bg.get_truecolor().hex) if bg and not bg.is_default else None
            backgrounds.append(fill)
            captions.append(bool(style.bold and ink == palette["blue"]))
            titles.append(bool(style.bold and ink == palette["title"]))

        masks = {
            "caption": captions,
            "title": titles,
            "current": [b == "tab" for b in backgrounds],
            "primary": [b == "accent" for b in backgrounds],
            "focus": [b == "focus" for b in backgrounds],
        }
        if y in (0, last) and "bar" in backgrounds:
            masks["bar"] = [b in ("bar", "focus", "accent", "tab") for b in backgrounds]
        elif y == last - 1:
            masks["hint"] = [True] * width
        elif y in (2, 3):
            masks["badge"] = [b == "bar" for b in backgrounds]
            # A badge can use caption ink, but is not a panel heading.
            masks["caption"] = [
                caption and not badge
                for caption, badge in zip(captions, masks["badge"], strict=True)
            ]
        focused = screen.focused
        if mono:
            masks = {}
            # Monochrome has no bar fill. Verify the painted labels on the edge rows.
            if y == last or (y == 0 and any(emphasis)):
                masks["bar"] = [True] * width
            if y == last - 1:
                masks["hint"] = [True] * width
            if y == 0:
                masks["current"] = emphasis
            elif y == last:
                # Bold can mark the primary action without implying keyboard focus.
                primary = emphasis.copy()
                if focused is not None and not focused.has_class("-recommended"):
                    for x in range(width):
                        if focused.region.contains(x, y):
                            primary[x] = bold[x] = False
                masks["primary"] = primary if any(primary) else bold
        if focused is not None:
            # A recommended button can also own focus. Decorative emphasis outside
            # the focused widget is never evidence of keyboard focus.
            # A reversed scrollbar thumb is not a keyboard focus cue.
            region = (
                focused.scrollable_content_region
                if isinstance(focused, VerticalScroll)
                else focused.region
            )
            owned = [region.contains(x, y) for x in range(width)]
            marked = y == last and "".join(
                char for char, inside in zip(row, owned, strict=True) if inside
            ).lstrip().startswith(("> ", "Enter "))
            cue = [
                owned[x]
                and (
                    emphasis[x]
                    or (not mono and backgrounds[x] == "focus")
                    or (marked and not mono and backgrounds[x] == "accent")
                )
                for x in range(width)
            ]
            if isinstance(focused, Input):
                # The caret inverts one cell inside an otherwise continuous focus fill.
                content = focused.content_region
                prefix = focused.value[: focused.cursor_position]
                x = content.x + cell_len(prefix) - focused.scroll_offset.x
                if (
                    content.contains(x, y)
                    and 0 < x < width - 1
                    and cue[x - 1]
                    and cue[x + 1]
                    and screen.get_style_at(x, y).bgcolor
                    == focused.get_component_rich_style("input--cursor").bgcolor
                ):
                    cue[x] = True
            masks["focus"] = cue
        else:
            masks.pop("focus", None)
        for role, flags in masks.items():
            for match in re.finditer("#+", "".join("#" if flag else "." for flag in flags)):
                start, end = match.span()
                label = "".join(row[start:end]).strip()
                if label:
                    roles.setdefault(role, []).append((start, y, end - start, label))
        # Selection highlights belong to the surrounding panel, not a new surface.
        panels.append(
            "".join("." if b == "bg" else "#" for b in backgrounds)
            if 0 < y < last - 1 and ("panel" in backgrounds or "focus" in backgrounds)
            else "." * width
        )
    return Contract(size=(width, height), panels=panel_boxes(panels), roles=roles)


def matches(role: str, expected: Span, actual: Span) -> bool:
    x, y, width, text = expected
    left, top, columns, value = actual
    if text.split() != value.split():
        return False
    if role == "bar":
        return (x, y, width) == (left, top, columns)
    if role == "hint":
        return y == top
    if role == "badge":
        return abs(x + width - left - columns) <= 1 and y == top
    if role in ("primary", "focus", "current"):
        return y == top and abs(x - left) <= 1 and width == columns
    return abs(x - left) <= 1 and abs(y - top) <= 1


def checked_roles(*, mono: bool) -> tuple[str, ...]:
    shared = ("current", "hint", "focus", "primary", "bar")
    return shared if mono else (*shared, "title", "badge", "caption")


def compare(expected: Contract, actual: Contract, *, mono: bool = False) -> dict[str, str]:
    """Keep diagnostics independent: never offset a missing landmark with other matches."""
    gaps = {}
    if tuple(expected["size"]) != tuple(actual["size"]):
        gaps["size"] = "terminal dimensions differ"
    panels = expected["panels"]
    observed = actual["panels"]
    if not mono and (
        len(panels) != len(observed)
        or any(
            abs(a - b) > 1
            for left, right in zip(panels, observed, strict=True)
            for a, b in zip(left, right, strict=True)
        )
    ):
        gaps["panels"] = f"expected {panels}, observed {observed}"
    for role in checked_roles(mono=mono):
        targets = expected["roles"].get(role, [])
        painted = actual["roles"].get(role, [])
        if len(targets) != len(painted) or any(
            not matches(role, a, b) for a, b in zip(targets, painted, strict=True)
        ):
            gaps[role] = f"expected {targets}, observed {painted}"
    return gaps
