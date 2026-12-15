"""Linux fd identity and exclusive same-directory quarantine."""

import ctypes
import os
import struct

from llm_recipes.domain.contracts import Problem, Reason

_AT_EMPTY_PATH = 0x1000
_STATX_BTIME = 0x800
_STATX_MNT_ID = 0x1000
_RENAME_NOREPLACE = 1


def identity(fd: int) -> tuple[int, int]:
    """Return nanosecond birth time and mount ID, including for bind mounts."""
    try:
        statx = ctypes.CDLL(None, use_errno=True).statx
    except AttributeError as exc:
        raise Problem(Reason.UNSUPPORTED, "Filesystem identity unavailable") from exc
    statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
    statx.restype = ctypes.c_int
    mask = _STATX_BTIME | _STATX_MNT_ID
    buffer = ctypes.create_string_buffer(256)
    if statx(fd, b"", _AT_EMPTY_PATH, mask, buffer) != 0:
        raise OSError(ctypes.get_errno(), "Cannot inspect filesystem identity")
    # Linux UAPI struct statx: stx_mask, stx_btime and stx_mnt_id.
    if struct.unpack_from("=I", buffer)[0] & mask != mask:
        raise Problem(Reason.UNSUPPORTED, "Filesystem lacks birth or mount identity")
    seconds, nanos = struct.unpack_from("=qI", buffer, 0x50)
    (mount,) = struct.unpack_from("=Q", buffer, 0x90)
    return seconds * 1_000_000_000 + nanos, mount


def quarantine(parent: int, name: str, destination: str) -> None:
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise Problem(Reason.UNSUPPORTED, "Exclusive quarantine unavailable") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(name), parent, os.fsencode(destination), _RENAME_NOREPLACE):
        raise OSError(ctypes.get_errno(), "Cannot quarantine removal target")
