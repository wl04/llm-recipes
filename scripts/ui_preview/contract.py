"""Extract zero-based cell ranges from the gallery's single-cell markup."""

from typing import TypedDict
from xml.etree import ElementTree

from .layout import Run

type Box = tuple[int, int, int, int]
type Span = tuple[int, int, int, str]


class Contract(TypedDict):
    size: tuple[int, int]
    panels: list[Box]
    roles: dict[str, list[Span]]


def contract(frame: Run) -> Contract:
    """Measure the rendered reference, including nested roles and padded surfaces."""
    roles: dict[str, list[Span]] = {}
    panels: list[Box] = []

    def visit(parent: ElementTree.Element, x: int, y: int) -> None:
        x += len(parent.text or "")
        for child in parent:
            text = "".join(child.itertext())
            width = len(text)
            for role in child.attrib["class"].split():
                if role == "panel":
                    for i, (left, top, columns, height) in enumerate(panels):
                        if (left, top + height, columns) == (x, y, width):
                            panels[i] = left, top, columns, height + 1
                            break
                    else:
                        panels.append((x, y, width, 1))
                else:
                    roles.setdefault(role, []).append((x, y, width, text.strip()))
            visit(child, x, y)
            x += width + len(child.tail or "")

    rows = frame.html.splitlines()
    for y, row in enumerate(rows):
        visit(ElementTree.fromstring(f"<row>{row}</row>"), 0, y)
    size = len(frame.plain.partition("\n")[0]), len(rows)
    return Contract(size=size, panels=panels, roles=roles)
