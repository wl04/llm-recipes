"""Render untrusted values as literal terminal text."""


def terminal_line(text: str) -> str:
    """Escape controls and line separators without hiding printable Unicode."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )
