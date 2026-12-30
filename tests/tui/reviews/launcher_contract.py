"""Fixture-specific launcher expectations, independent of the measured Textual output."""

from copy import deepcopy

from scripts.ui_preview.contract import Contract
from tests.tui.reviews.visual import checked_roles


def runtime_workspace(key: str, expected: Contract, *, mono: bool) -> None:
    """Keep selection and its context together, except in full-width read-only Details."""
    columns, rows = expected["size"]
    roles = expected["roles"]
    gutter = {80: 2, 120: 4, 160: 8}[columns]
    width = columns - 2 * gutter
    footer = rows - 1
    tab = (gutter + 19, 0, 8, "Runtimes") if mono else (gutter + 18, 0, 10, "Runtimes")
    roles["current"] = [tab]
    roles["title"] = [(gutter + 1, 2, 8, "Runtimes")]
    badge = "1 release" if key in ("B01", "B03") else "3 releases"
    badge_width = len(badge) + 2
    roles["badge"] = [(columns - gutter - badge_width, 2, badge_width, badge)]
    if key == "B03":
        expected["panels"] = [(gutter, 6, width, rows - 9)]
        roles["caption"] = [
            (gutter, 4, 27, "Details   Radiance  v2.10.1"),
            (gutter + 2, 7, 34, "Technical details · build inputs"),
        ]
        roles["focus"] = []
        roles["primary"] = []
        hint = "Read only. Back returns to Runtimes."
        commands = "Esc Back s Hide details Ctrl+O More ? Help"
    else:
        if columns >= 120:
            left = (width - 3) // 2
            right = gutter + left + 3
            expected["panels"] = [
                (gutter, 4, left, rows - 7),
                (right, 4, width - left - 3, rows - 7),
            ]
            caption_x, caption_y = right + 2, 5
        else:
            left = width
            height = 9 if key == "B07" else 7
            top = rows - 3 - height
            expected["panels"] = [(gutter, 4, width, top - 7), (gutter, top, width, height)]
            caption_x, caption_y = gutter, top - 2
        row = 7
        if key == "B01":
            row += 2 if columns >= 120 else 1
        status = {"B07": "Building", "B08": "Built"}.get(key, "Available")
        roles["focus"] = [(gutter + 2, row, left - 4, f"Radiance v2.10.1 {status}")]
        heading = {"B07": "Running", "B08": "Succeeded"}.get(key, "Build requirements")
        subject = f"{heading}   Radiance  v2.10.1"
        roles["caption"] = [(caption_x, caption_y, len(subject), subject)]
        if key in ("B01", "B02"):
            action = gutter + 12 if key == "B01" else gutter
            roles["primary"] = [(action, footer, 21, "Enter Build v2.10.1")]
            hint = "Ready to build Radiance v2.10.1."
            commands = "Enter Build v2.10.1 s Details Ctrl+O More ? Help"
            if key == "B01":
                commands = "Esc Back " + commands
        else:
            roles["primary"] = [(gutter, footer, 12, "j View job")]
            commands = "j View job s Details Ctrl+O More ? Help"
            if key == "B07":
                hint = "Building in the background."
                roles["caption"].append((gutter + 1, footer - 1, len(hint), hint))
            else:
                hint = "Radiance v2.10.1 built locally."
    roles["hint"] = [(0, footer - 1, columns, hint)]
    roles["bar"][-1] = (0, footer, columns, commands)


def launcher_contract(key: str, reference: Contract, *, mono: bool, store: str) -> Contract:
    """Apply approved terminal and fixture differences without changing the raw reference."""
    expected = deepcopy(reference)
    columns, rows = expected["size"]
    roles = expected["roles"]

    def label(role: str, text: str, index: int = 0) -> None:
        x, y, width, _ = roles[role][index]
        if role == "badge":
            # Preserve right alignment and one cell of padding on each side.
            x += width - len(text) - 2
            width = len(text) + 2
        elif role in ("caption", "title"):
            width = len(text)
        elif role == "hint":
            x, width = 0, columns
        roles[role][index] = (x, y, width, text)

    def padding(role: str, cells: int) -> None:
        x, y, width, text = roles[role][0]
        roles[role][0] = (x, y, width + 2 * cells, text)

    if "current" in roles:
        label("bar", "Profiles Models Runtimes Instances Jobs")
        if mono:
            padding("current", -1)

    if key == "W01":
        label("title", "Library")
        label("hint", "No service will start. Reuse verified files.")
        left, top, width, _ = expected["panels"][0]
        roles["primary"] = [(left, rows - 1, 20, "Enter Prepare Desk")]
        label("bar", "Enter Prepare Desk n New profile… u Edit Ctrl+O More ? Help", -1)
        if columns >= 120:
            expected["panels"] = [
                (x, y, width, rows - y - 3) for x, y, width, _ in expected["panels"]
            ]
            right = expected["panels"][1][0]
            heading = top + 1
            decision = heading
            selected = heading + 2
        else:
            right = left
            heading = top
            selected = top + 1
            decision = top + 4
            expected["panels"] = [
                (left, top, width, 3),
                (right, decision, width, rows - decision - 3),
            ]
        roles["caption"] = [
            (left, heading, 14, "Saved profiles"),
            (right + 2, decision, 17, "Needs preparation"),
        ]
        roles["focus"] = [(left, selected, width, "Desk Needs preparation")]
    elif key == "B00":
        left = roles["primary"][0][0]
        label("focus", "Create a profile   Choose a model and runtime")
        roles["primary"] = [(left, rows - 1, 24, "Enter Create a profile")]
        label("bar", "Enter Create a profile Ctrl+O More ? Help", -1)
        x, y, width, height = expected["panels"][0]
        top = y + height + 1
        wide = columns >= 120
        expected["panels"].append((x, top, width, 6 if wide else 4))
        roles["caption"].append((x + 2, top + int(wide), 11, "This device"))
        label("hint", "Storage verified. Use the arrow keys, then Enter to choose.")
    elif key in ("B01", "B02", "B03", "B07", "B08"):
        runtime_workspace(key, expected, mono=mono)
    elif key == "X12":
        label("badge", "1 running job")
        label("caption", "Quit will not cancel work")
        label("hint", f"Reopen Jobs in {store} to check progress.")
    elif key == "X13":
        label("caption", "Quit will not cancel work")
    elif key == "X04N" and mono:
        # Only the editable content reverses; both two-cell gutters stay neutral.
        x, y, width, text = roles["focus"][0]
        roles["focus"][0] = (x + 2, y, width - 4, text)

    # Colored buttons include the outer padding; reverse video covers the inner label.
    if not mono:
        if key in ("B00", "W01", "X04N"):
            padding("primary", 1)
        if key in ("X12C", "X12", "X13"):
            padding("focus", 1)
    # Nested preview styles (e.g. key, idle) are not independent launcher landmarks.
    expected["roles"] = {role: roles[role] for role in checked_roles(mono=mono) if role in roles}
    if mono:
        expected["panels"] = []
    return expected
