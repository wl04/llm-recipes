"""Human status rendering retains plain text for nonterminal consumers."""

import io

import pytest
from terminal_output import status_line


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("status", ["ready", "blocked", "warning", "unknown", "skipped"])
def test_status_line_omits_ansi_when_output_is_redirected(status: str) -> None:
    result = status_line(status, "Image", "example:tag", stream=io.StringIO())

    assert result == f"[{status.upper()}] Image: example:tag"
    assert "\033" not in result


def test_status_line_colours_status_when_output_is_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    result = status_line("ready", "Image", "example:tag", stream=Terminal())

    assert "\033[1;32m[READY]\033[0m" in result
    assert result.endswith("Image: example:tag")


@pytest.mark.parametrize("setting", ["NO_COLOR", "TERM"])
def test_status_line_omits_ansi_when_colour_is_disabled(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv(setting, "dumb" if setting == "TERM" else "")

    result = status_line("blocked", "Docker", "unavailable", stream=Terminal())

    assert result == "[BLOCKED] Docker: unavailable"
