"""Shared semantic colors for the launcher and the startup chooser."""

from textual.app import App
from textual.theme import Theme

_DARK = Theme(
    name="textual-dark",
    primary="#c2d9ff",
    secondary="#99c9ff",
    accent="#7be2c5",
    foreground="#e4edf7",
    background="#101720",
    surface="#1b2735",
    panel="#1b2735",
    success="#88e4b1",
    warning="#ffcd78",
    error="#ffaaa3",
    variables={
        "launcher-title": "#ffffff",
        "launcher-bar": "#202e3e",
        "launcher-muted": "#a6b8cc",
        "launcher-key": "#a5cdfb",
        "launcher-selected": "#264147",
        "launcher-on-focus": "#10233c",
        "launcher-on-primary": "#0d2929",
        "block-cursor-background": "#c2d9ff",
        "block-cursor-foreground": "#10233c",
        "block-cursor-text-style": "bold",
    },
)
_LIGHT = Theme(
    name="textual-light",
    primary="#183e70",
    secondary="#154f91",
    accent="#006950",
    foreground="#192f44",
    background="#ffffff",
    surface="#edf2f7",
    panel="#edf2f7",
    success="#006645",
    warning="#884700",
    error="#a01f39",
    dark=False,
    variables={
        "launcher-title": "#0b2033",
        "launcher-bar": "#e1e8f0",
        "launcher-muted": "#485d71",
        "launcher-key": "#144b83",
        "launcher-selected": "#c7e7de",
        "launcher-on-focus": "#ffffff",
        "launcher-on-primary": "#ffffff",
        "block-cursor-background": "#183e70",
        "block-cursor-foreground": "#ffffff",
        "block-cursor-text-style": "bold",
    },
)


class LauncherAppearance(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.register_theme(_DARK)
        self.register_theme(_LIGHT)
        self.refresh_css(animate=False)

    def get_theme_variable_defaults(self) -> dict[str, str]:
        return dict(_DARK.variables if self.current_theme.dark else _LIGHT.variables)
