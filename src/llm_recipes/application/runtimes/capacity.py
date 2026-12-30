"""Read-only image storage observation for a reviewed Docker engine."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class Capacity:
    """Bytes available to the user. Shared space appears only in docker."""

    docker: int | None = None
    containerd: int | None = None
    layout: Literal["unknown", "docker", "shared", "separate"] = "unknown"
