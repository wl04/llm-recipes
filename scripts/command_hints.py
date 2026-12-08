"""Render copyable next steps for people running the CLI."""

import os
import shlex
from collections.abc import Sequence
from typing import TextIO


def colour_enabled(stream: TextIO | None) -> bool:
    """Use colour only for interactive terminals that have not opted out."""
    return (
        stream is not None
        and stream.isatty()
        and "NO_COLOR" not in os.environ
        and os.environ.get("TERM") != "dumb"
    )


def highlight(text: str, style: str, *, stream: TextIO | None = None) -> str:
    return f"\033[{style}m{text}\033[0m" if colour_enabled(stream) else text


def command_hint(label: str, *commands: Sequence[str], stream: TextIO | None = None) -> str:
    """Render copyable shell commands with a shared terminal highlight."""
    return _format_hint(label, [shlex.join(command) for command in commands], stream)


def link_hint(label: str, url: str, *, stream: TextIO | None = None) -> str:
    """Render a URL without shell quoting."""
    return _format_hint(label, [url], stream)


def _format_hint(label: str, lines: list[str], stream: TextIO | None) -> str:
    lines = [highlight(line, "1;33", stream=stream) for line in lines]
    return "\n" + label + "\n\n" + "\n".join(lines)
