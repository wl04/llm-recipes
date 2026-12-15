"""Atomic publication and quarantine under a pinned Linux directory."""

import ctypes
import os

from llm_recipes.domain.contracts import Problem, Reason

_RENAME_NOREPLACE = 1


def exclusive(parent: int, name: str, destination: str) -> None:
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise Problem(Reason.UNSUPPORTED, "Exclusive rename unavailable") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(name), parent, os.fsencode(destination), _RENAME_NOREPLACE):
        raise OSError(ctypes.get_errno(), "Cannot rename without replacing an existing file")
