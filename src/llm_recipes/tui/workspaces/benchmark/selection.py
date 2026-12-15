"""Keep the displayed workload and service binding fixed across replacement reviews."""

from dataclasses import asdict, dataclass

from llm_recipes.application.benchmarking import INSTALL, RUN, Descriptor, Preset
from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import Request, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.tui.workspaces.instances.identity import identity


def _eligible(row: Row) -> bool:
    return (
        "connect" in row.actions
        and "stop" in row.actions
        and bool(row.revision)
        and identity(row) is not None
        and type(dict(row.details).get("profile_revision")) is int
    )


def candidates(service: Performance, snapshot: Snapshot, row: Row) -> tuple[Row, ...]:
    if (
        not service.store
        or snapshot.store != service.store
        or snapshot.problem
        or not snapshot.fresh
        or row not in snapshot.rows
        or not row.key
        or not row.revision
    ):
        raise Problem(Reason.CHANGED, "Selection unavailable. Return and refresh.")
    current = service.observations.observe(Workspace.INSTANCES)
    if current.problem:
        raise Problem(current.problem, " ".join(current.blockers) or "Cannot inspect instances")
    if current.scope != Workspace.INSTANCES or current.store != service.store or not current.fresh:
        raise Problem(Reason.CHANGED, "Instance inventory changed. Return and refresh.")
    if snapshot.scope == Workspace.INSTANCES:
        matches = [item for item in current.rows if item.key == row.key]
        if (
            len(matches) != 1
            or not _eligible(matches[0])
            or matches[0].revision != row.revision
            or matches[0].details != row.details
        ):
            raise Problem(
                Reason.CHANGED, "Select the same ready, idle instance. Return and refresh."
            )
        return (row,)
    if snapshot.scope != Workspace.PROFILES or not row.revision.isdecimal():
        raise Problem(Reason.INVALID, "Select a saved profile or running instance.")
    return tuple(
        item
        for item in current.rows
        if _eligible(item)
        and (facts := dict(item.details)).get("profile") == row.key
        and str(facts["profile_revision"]) == row.revision
    )


def _changed() -> Problem:
    return Problem(Reason.CHANGED, "Benchmark selection changed. Return and refresh.")


def _check_request(store: str, request: Request, review: Review) -> None:
    if (
        review.store != store
        or review.operation != request.operation
        or review.target != request.target
        or dict(review.facts).get("request") != canonical(dict(request.options))
        or len(review.steps) != 1
        or review.steps[0].kind != request.operation
        or review.steps[0].target != request.target
    ):
        raise _changed()


@dataclass(frozen=True, slots=True)
class Selection:
    snapshot: Snapshot
    row: Row
    provider: Descriptor
    preset: Preset
    borrowed: Row | None

    def request(self) -> Request:
        options: Options = (("provider", self.provider.name), ("preset", self.preset.name))
        if self.snapshot.scope == Workspace.PROFILES:
            options += (
                (("instance", self.borrowed.key),) if self.borrowed else (("temporary", True),)
            )
        return Request(RUN, self.row.key, options, self.snapshot.offline)

    def guard(self, review: Review) -> None:
        _check_request(self.snapshot.store, self.request(), review)
        step = review.steps[0]
        inputs = dict(step.inputs)
        facts = dict(review.facts)
        expected = {
            "provider": self.provider.name,
            "version": self.provider.version,
            "preset": self.preset.name,
            "load": self.preset.load,
            "scope": "borrowed" if self.borrowed else "temporary",
            "instance": self.borrowed.key if self.borrowed else "",
        }
        if not expected.items() <= facts.items() or not facts.items() <= inputs.items():
            raise _changed()
        # Only the resolved workload records the preset's full phase list.
        workload = inputs.get("workload")
        if not isinstance(workload, str):
            raise _changed()
        plan = document(workload.encode())
        if (
            plan.get("provider") != self.provider.name
            or plan.get("version") != self.provider.version
            or canonical(plan.get("preset")) != canonical(asdict(self.preset))
            or type(inputs.get("profile_revision")) is not int
        ):
            raise _changed()
        if self.borrowed:
            binding = dict(self.borrowed.details)
            if (
                "borrow" not in step.access
                or "temporary-start" in step.access
                or "teardown" in step.access
                or inputs.get("revision") != self.borrowed.revision
                or facts.get("model") != binding.get("served_id")
                or facts.get("url") != self.borrowed.summary
                or any(
                    key not in binding or inputs.get(key) != binding[key]
                    for key in ("port", "service", "profile", "profile_revision", "image")
                )
            ):
                raise _changed()
        elif (
            not {"temporary-start", "teardown"}.issubset(step.access)
            or "borrow" in step.access
            or str(inputs.get("profile_revision")) != self.row.revision
            or inputs.get("served_id") != facts.get("model")
            or dict(self.row.details).get("service")
            != f"127.0.0.1:{inputs.get('port')} / {facts.get('model')}"
        ):
            raise _changed()


def guard_install(store: str, request: Request, provider: Descriptor, review: Review) -> None:
    _check_request(store, request, review)
    inputs = dict(review.steps[0].inputs)
    if (
        request.operation != INSTALL
        or inputs.get("store") != store
        or inputs.get("version") != provider.version
        or review.claims != (f"benchmark:{provider.name}",)
    ):
        raise _changed()
