"""Atomic publication and quarantine under pinned Linux directories."""

import ctypes
import os

from llm_recipes.domain.contracts import Problem, Reason

_RENAME_NOREPLACE = 1


def exclusive(parent: int, name: str, destination: str) -> None:
    exclusive_between(parent, name, parent, destination)


def exclusive_between(source_parent: int, name: str, target_parent: int, destination: str) -> None:
    """Rename relative to directory handles without replacement or a cross-device fallback."""
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise Problem(Reason.UNSUPPORTED, "Exclusive rename unavailable") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(
        source_parent, os.fsencode(name), target_parent, os.fsencode(destination), _RENAME_NOREPLACE
    ):
        raise OSError(ctypes.get_errno(), "Cannot rename without replacing an existing file")
