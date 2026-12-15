"""One noninteractive process per launch attempt. The journal arbitrates all claims."""

import subprocess
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from uuid import UUID

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.paths import Roots


@dataclass(frozen=True)
class Detached:
    """Bootstrap supplies a fixed installed entry point, never a command from an approval."""

    command: tuple[str, ...]
    roots: Roots

    def __call__(self, job_id: str, revision: int) -> None:
        try:
            if str(UUID(job_id)) != job_id or type(revision) is not int or revision < 1:
                raise ValueError
        except ValueError as exc:
            raise Problem(Reason.INVALID, "Invalid worker request") from exc
        process = subprocess.Popen(
            (*self.command, job_id, str(revision)),
            cwd="/",
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin:/bin",
                "HOME": str(Path.home()),
                "XDG_CONFIG_HOME": str(self.roots.config.parent),
                "XDG_STATE_HOME": str(self.roots.state.parent),
                "XDG_CACHE_HOME": str(self.roots.cache.parent),
                "LLM_RECIPES_DATA": str(self.roots.data),
            },
        )
        # Reap the child while the UI remains open without holding the UI process alive.
        Thread(target=process.wait, daemon=True).start()
