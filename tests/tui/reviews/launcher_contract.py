"""Fixture-specific launcher expectations, independent of the measured Textual output."""

from copy import deepcopy

from scripts.ui_preview.contract import Contract
from tests.tui.reviews.visual import checked_roles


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
    elif key == "B01":
        label("badge", "1 match")
        x, y, width, _ = roles["focus"][0]
        roles["focus"][0] = (x, y - 2, width, "Radiance v2.10.1 Available")
        label("caption", "Releases Filter:")
        label("bar", "Enter Review build Esc Back", -1)
    elif key == "B02":
        label("caption", "Changes on daemon-a")
    elif key in ("B07", "B08"):
        # Back retains focus. The fixture worker runs outside this session.
        left = roles["focus"][0][0] - (12 if key == "B07" else 35)
        roles["focus"] = [(left, rows - 1, 10 if mono else 12, "Esc Back")]
        if key == "B07":
            label("caption", "Build steps", 1)
            label("hint", "Running outside this session. Back hides progress.")
            label("bar", "Esc Back j View job s Details Ctrl+O More ? Help", -1)
            roles["primary"] = [(left + 12, rows - 1, 12, "j View job")]
        else:
            label("hint", "Build finished. View installation to check the image.")
            actions = "Esc Back i View installation j View job s Details Ctrl+O More"
            label("bar", actions + (" ? Help" if columns >= 120 else ""), -1)
            roles["primary"] = [(left + 12, rows - 1, 21, "i View installation")]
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
        if key in ("B03", "X12C", "X12", "X13"):
            padding("focus", 1)
    # Nested preview styles (e.g. key, idle) are not independent launcher landmarks.
    expected["roles"] = {role: roles[role] for role in checked_roles(mono=mono) if role in roles}
    if mono:
        expected["panels"] = []
    return expected
