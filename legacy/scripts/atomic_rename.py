"""Linux descriptor-relative no-replace moves for lifecycle operations."""

import ctypes
import errno
import os


def rename_without_replacement(
    directory: int, source: str, destination: str, *, destination_directory: int | None = None
) -> None:
    """Move between pinned directories without replacing an existing entry."""
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "Atomic directory rename is unavailable")
    no_replace = 1
    result = renameat2(
        directory,
        os.fsencode(source),
        directory if destination_directory is None else destination_directory,
        os.fsencode(destination),
        no_replace,
    )
    if result != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), destination)
