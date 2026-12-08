"""Semantic terminal messages; machine output and stored logs stay plain."""

from typing import TextIO

from command_hints import highlight

STATUS_STYLES = {
    "ready": "bold green",
    "pass": "bold green",
    "success": "bold green",
    "step": "bold cyan",
    "reused": "bold cyan",
    "needs-preparation": "bold yellow",
    "warning": "bold yellow",
    "warn": "bold yellow",
    "unknown": "bold yellow",
    "blocked": "bold red",
    "fail": "bold red",
    "error": "bold red",
    "skipped": "dim",
    "skip": "dim",
}
ANSI_STYLES = {
    "bold green": "1;32",
    "bold cyan": "1;36",
    "bold yellow": "1;33",
    "bold red": "1;31",
    "dim": "2",
}


def status_line(status: str, label: str, detail: str, *, stream: TextIO | None = None) -> str:
    """Render a status without relying on colour to convey its meaning."""
    marker = f"[{status.upper()}]"
    style = STATUS_STYLES.get(status.lower())
    if style:
        marker = highlight(marker, ANSI_STYLES[style], stream=stream)
    return f"{marker} {label}: {detail}"
