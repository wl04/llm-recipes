"""Advisory observations for one build preview, outside the durable approval."""

from dataclasses import dataclass, field

from llm_recipes.domain.contracts import Review

from .capacity import Capacity
from .download import Download


@dataclass(frozen=True, slots=True)
class BuildPreview:
    review: Review
    capacity: Capacity = field(default_factory=Capacity)
    download: Download | None = None
