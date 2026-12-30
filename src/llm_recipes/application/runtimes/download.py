"""Runtime image transfer estimates."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Download:
    """Unique compressed layer bytes and the upper bound still needed after cache checks."""

    full: int
    remaining: int
