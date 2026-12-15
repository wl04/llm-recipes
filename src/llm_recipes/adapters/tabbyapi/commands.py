"""Public settings and exact runtime command vocabulary."""

import re

from llm_recipes.application.contracts import Setting

START = ("/runtime/start", "--model", "/model", "tabbyapi")
CONVERT = ("/runtime/convert", "--model", "/model", "--output", "/output", "tabbyapi", "draft")
_CACHE_BITS = (4, 6, 8)
_DRAFT_BITS = (3, 4, 5, 6, 8)
_EFFECTS = ("capacity", "restart", "verification")
SETTINGS: tuple[Setting, ...] = (
    Setting(
        "context",
        "Context",
        "int",
        4096,
        "Maximum tokens in a single sequence, in multiples of 256.",
        _EFFECTS,
        "tokens",
        1024,
        131072,
        multiple_of=256,
    ),
    Setting(
        "draft",
        "Draft model",
        "bool",
        False,
        "Use a matching native EXL3 draft or convert an unquantized draft on the GPU.",
        ("draft", *_EFFECTS),
    ),
    Setting(
        "cache_bits",
        "KV cache precision",
        "choice",
        4,
        "Use the same key and value precision for the model and optional draft.",
        _EFFECTS,
        "bits",
        choices=_CACHE_BITS,
        advanced=True,
    ),
    Setting(
        "draft_bits",
        "Draft conversion precision",
        "choice",
        4,
        "Target bits per weight for an unquantized draft. Does not requantize native drafts.",
        ("draft", *_EFFECTS),
        "bits/weight",
        choices=_DRAFT_BITS,
        requires=(("draft", True),),
        advanced=True,
    ),
)


def valid_command(argv: tuple[str, ...]) -> bool:
    """Accept only canonical arguments supplied by the TabbyAPI adapter."""
    if type(argv) is not tuple or len(argv) != 8 or not all(type(arg) is str for arg in argv):
        return False
    if argv[:7] == CONVERT:
        return argv[-1] in tuple(map(str, _DRAFT_BITS))
    context, mode, bits, name = argv[4:]
    return (
        argv[:4] == START
        and re.fullmatch(r"[1-9][0-9]{3,5}", context) is not None
        and 1024 <= int(context) <= 131072
        and int(context) % 256 == 0
        and mode in ("draft", "plain")
        and bits in tuple(map(str, _CACHE_BITS))
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name) is not None
    )
