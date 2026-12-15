"""Compare artifact dependencies without editing profiles or live snapshots."""

from collections.abc import Callable

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.application.runtimes.updates import Impact, Profile
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.domain.preparation import State, ordered

from . import Target


def _identities(target: Target) -> dict[str, str]:
    keys: dict[str, str] = {}
    for item in ordered(target.needs):
        step = item.producer
        if item.state == State.DISABLED:
            continue
        if item.state == State.VERIFIED:
            keys[item.key] = item.proof
        elif step is None:
            raise Problem(Reason.UNAVAILABLE, "Cannot compare unresolved input", item.key)
        else:
            dependencies = tuple((key, keys[key]) for key in step.requires)
            keys[item.key] = digest((step.kind, step.inputs, dependencies))
    return keys


def _service(target: Target, resources: dict[str, str]) -> str:
    fields = dict(target.identity)
    fields.pop("revision", None)
    fields.pop("name", None)
    return digest((fields, dict(target.settings), resources))


def impact(current: Target, proposed: Target) -> Impact:
    before, after = _identities(current), _identities(proposed)
    reused = []
    conversions = []
    for item in ordered(proposed.needs):
        if before.get(item.key) == after.get(item.key):
            if item.state == State.VERIFIED:
                reused.append(item.key)
        elif item.producer and item.producer.kind == "convert":
            conversions.append(item.key)
    restart = _service(current, before) != _service(proposed, after)
    return Impact(tuple(reused), tuple(conversions), restart, restart)


def project_update(
    profile: Profile, proposed: Runtime, resolve: Callable[[str, Runtime], Target]
) -> Impact | None:
    """Return unknown when either exact selection cannot be established."""
    try:
        current = resolve(profile.id, profile.runtime)
        candidate = resolve(profile.id, proposed)
        for target, pin in ((current, profile.runtime), (candidate, proposed)):
            if (
                dict(target.identity).get("release") != pin.bundle
                or target.compatibility in ("unsupported", "unknown")
                or target.blockers
            ):
                return None
        return impact(current, candidate)
    except Problem as exc:
        if exc.reason in (Reason.UNAVAILABLE, Reason.MISSING, Reason.CHANGED, Reason.UNSUPPORTED):
            return None
        raise
