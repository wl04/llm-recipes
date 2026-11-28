"""Render copyable next steps for people running the CLI."""

import os
import shlex
from collections.abc import Sequence
from typing import TextIO


def command_hint(label: str, *commands: Sequence[str], stream: TextIO | None = None) -> str:
    """Render copyable shell commands with a shared terminal highlight."""
    return _format_hint(label, [shlex.join(command) for command in commands], stream)


def link_hint(label: str, url: str, *, stream: TextIO | None = None) -> str:
    """Render a URL without shell quoting."""
    return _format_hint(label, [url], stream)


def _format_hint(label: str, lines: list[str], stream: TextIO | None) -> str:
    if (
        stream is not None
        and stream.isatty()
        and "NO_COLOR" not in os.environ
        and os.environ.get("TERM") != "dumb"
    ):
        lines = [f"\033[1;33m{line}\033[0m" for line in lines]
    return "\n" + label + "\n\n" + "\n".join(lines)
