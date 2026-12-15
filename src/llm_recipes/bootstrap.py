"""Compose local providers. Construction must not read the database or probe the host."""

import time
from dataclasses import asdict, dataclass
from pathlib import Path

from llm_recipes.application.contracts import Finding, Row, Snapshot, Workspace
from llm_recipes.application.diagnostics import Check, Doctor
from llm_recipes.domain.contracts import Problem, digest
from llm_recipes.infrastructure.database import Store, host_authority
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.processes import LocalRunner, Runner


@dataclass(frozen=True)
class Launcher:
    store: Store
    jobs: Jobs
    offline: bool
    host: LinuxHost
    docker: Docker

    def _checks(self, scope: str, target: str) -> tuple[Check, ...]:
        checks = (
            Check("store", self.store.identity),
            *self.host.checks(self.store.roots.data, optional_tools=("pi", "betterbench")),
            self.docker.check(),
        )
        if scope == "profile" and target:
            return (*checks, Check("profile", None))
        return checks

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        return Doctor(self._checks).diagnose(scope, target)

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        store = ""
        try:
            store = self.store.identity()
            rows = self._rows(scope)
            if subject:
                rows = tuple(row for row in rows if row.key == subject)
        except Problem as exc:
            return Snapshot(
                scope,
                store,
                "",
                time.time(),
                problem=exc.reason,
                blockers=(exc.detail,),
                fresh=False,
                offline=self.offline,
            )
        revision = digest([asdict(row) for row in rows])
        return Snapshot(scope, store, revision, time.time(), rows, offline=self.offline)

    def _rows(self, scope: Workspace) -> tuple[Row, ...]:
        if scope == Workspace.JOBS:
            return tuple(
                Row(
                    job.id,
                    str(job.revision),
                    job.review.operation,
                    job.state,
                    job.review.target,
                    (("steps", len(job.progress)), ("attempt", job.attempt)),
                    job.actions,
                )
                for job in self.jobs.recent()
            )
        if scope == Workspace.INSTANCES:
            self.docker.inventory(self.docker.access())
        with self.store.read() as db:
            return tuple(
                Row(row["id"], str(row["revision"]), row["label"], "Registered")
                for row in db.execute(
                    "SELECT id,revision,label FROM resources WHERE kind=? ORDER BY label,id",
                    (scope.value.removesuffix("s"),),
                )
            )


def launcher(
    data: Path | None,
    offline: bool,
    *,
    authority: Path | None = None,
    host: LinuxHost | None = None,
    run: Runner | None = None,
) -> Launcher:
    roots = Roots.resolve(data)
    store = Store(roots, authority if authority is not None else host_authority())
    host = host if host is not None else LinuxHost()
    docker = Docker(run if run is not None else LocalRunner(), gpus=host.gpus)
    return Launcher(store, Jobs(store), offline, host, docker)
