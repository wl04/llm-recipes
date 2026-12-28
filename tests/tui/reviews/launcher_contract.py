"""Fixture-specific launcher expectations, independent of the measured Textual output."""

from copy import deepcopy

from scripts.ui_preview.contract import Contract
from tests.tui.reviews.visual import checked_roles


def inline_build(key: str, expected: Contract, *, mono: bool) -> None:
    """Keep the release decision, evidence and receipt in one centered build pane."""
    columns, rows = expected["size"]
    roles = expected["roles"]
    width = min(94, columns - 4)
    left = (columns - width) // 2
    height = {"B01": 16, "B02": 18, "B03": rows - 6, "B07": 11, "B08": 9}[key]
    expected["panels"] = [(left, 4, width, height)]
    roles["title"] = [(left + 1, 2, 15, "Build a runtime")]
    badge = {"B03": "Details", "B07": "Running", "B08": "Succeeded"}.get(key, "Build only")
    badge_width = len(badge) + 2
    roles["badge"] = [(left + width - badge_width, 2, badge_width, badge)]
    roles["caption"] = []
    roles["focus"] = []
    roles["primary"] = []
    footer = rows - 1
    gutter = {80: 2, 120: 4, 160: 8}[columns]
    action = gutter + 12  # Esc Back and its spacing.
    if key in ("B01", "B02"):
        roles["focus"] = [(left + 2, 7, width - 4, "Radiance v2.10.1 Available")]
        roles["primary"] = [(action, footer, 21, "Enter Build v2.10.1")]
        hint = "No model will start or run tests."
        commands = "Esc Back Enter Build v2.10.1 s Details Ctrl+O More ? Help"
    else:
        roles["caption"] = [(left + 2, 5, 17, "Radiance v2.10.1")]
        if key == "B03":
            roles["caption"].append((left + 2, 7, 34, "Technical details · build inputs"))
            hint = "Read only. Back returns to the build."
            commands = "Esc Back s Hide details Ctrl+O More ? Help"
        elif key == "B07":
            hint = "Running outside this session. Back hides progress."
            roles["caption"].append((gutter + 1, footer - 1, len(hint), hint))
            roles["primary"] = [(action, footer, 12, "j View job")]
            commands = "Esc Back j View job s Details Ctrl+O More ? Help"
        else:
            hint = "No model was started or tested."
            roles["focus"] = [(action, footer, 12, "Enter Done")]
            if mono:
                roles["primary"] = roles["focus"].copy()
            commands = "Esc Back Enter Done j View job s Details Ctrl+O More"
            if columns >= 120:
                commands += " ? Help"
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
        label("hint", "Prepared. Review the saved profile before starting.")
        left = roles["primary"][0][0]
        roles["primary"] = [(left, rows - 1, 20, "Enter View profile")]
        if columns >= 120:
            expected["panels"] = [
                (x, y, width, rows - y - 3) for x, y, width, _ in expected["panels"]
            ]
        actions = "Enter View profile g Review start p Prepare… u Edit"
        if columns >= 120:
            actions += " t Install runtime…"
        if columns >= 160:
            actions += " / Filter"
        actions += " Ctrl+O More" + (" ? Help" if columns >= 120 else "")
        label("bar", actions, -1)
    elif key == "B00":
        left = roles["primary"][0][0]
        roles["primary"] = [(left, rows - 1, 23, "Enter Build a runtime")]
        label("bar", "Enter Build a runtime Ctrl+O More ? Help", -1)
        x, y, width, height = expected["panels"][0]
        top = y + height + 1
        wide = columns >= 120
        expected["panels"].append((x, top, width, 6 if wide else 4))
        roles["caption"].append((x + 2, top + int(wide), 11, "This device"))
        label("hint", "Storage verified. Use the arrow keys, then Enter to choose.")
    elif key in ("B01", "B02", "B03", "B07", "B08"):
        inline_build(key, expected, mono=mono)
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
        if key in ("B00", "X04N"):
            padding("primary", 1)
        if key in ("X12C", "X12", "X13"):
            padding("focus", 1)
    # Nested preview styles (e.g. key, idle) are not independent launcher landmarks.
    expected["roles"] = {role: roles[role] for role in checked_roles(mono=mono) if role in roles}
    if mono:
        expected["panels"] = []
    return expected
