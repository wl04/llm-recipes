"""Select local implementations at the installed application boundary."""

from dataclasses import dataclass
from pathlib import Path

from llm_recipes.infrastructure.database import Store, host_authority
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots


@dataclass(frozen=True)
class Launcher:
    store: Store
    jobs: Jobs
    offline: bool


def launcher(data: Path | None, offline: bool, *, authority: Path | None = None) -> Launcher:
    roots = Roots.resolve(data)
    store = Store(roots, authority if authority is not None else host_authority())
    return Launcher(store, Jobs(store), offline)
