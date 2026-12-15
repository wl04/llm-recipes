"""Project a single pinned dependency graph into a review and exact producer bindings."""

from dataclasses import asdict, dataclass, replace

from llm_recipes.application.contracts import Job, Request
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Need, Output, State, Work, costs, ordered

from . import Provider, Target, verification_targets

_BUILD = frozenset({"pull-base", "build-image"})
_PREPARE = _BUILD | {"download", "pull-image", "convert", "verify"}


def _validate(request: Request, needs: tuple[Need, ...]) -> None:
    expected = verification_targets(request)
    allowed = _BUILD if request.operation == "runtimes.build" else _PREPARE
    tests = []
    for item in needs:
        step = item.producer
        if not step:
            continue
        if step.kind not in allowed:
            raise Problem(Reason.INVALID, "Effect outside requested operation", step.kind)
        if step.kind == "verify":
            fields = dict(step.inputs)
            profile = fields.get("profile")
            if (
                not isinstance(profile, str)
                or fields.get("lifecycle") != "temporary"
                or step.allow_reuse
            ):
                raise Problem(Reason.INVALID, "Expected an explicit temporary verification")
            tests.append(profile)
    if tuple(sorted(tests)) != expected:
        raise Problem(Reason.CHANGED, "Verification targets changed")


def original(review: Review) -> Request:
    raw = dict(review.facts).get("request")
    if not isinstance(raw, str):
        raise Problem(Reason.INVALID, "Missing preparation request")
    options = []
    for key, value in document(raw.encode()).items():
        if value is not True:
            raise Problem(Reason.INVALID, "Unexpected preparation option")
        options.append((key, value))
    return Request(review.operation, review.target, tuple(options), review.offline)


def _breakdown(item: Need) -> dict[str, object]:
    return {
        "role": item.role,
        "key": item.key,
        "state": item.state,
        "reason": item.reason,
        "remedy": item.remedy,
        "bytes": item.producer.size if item.producer else None,
        "partial": item.partial,
        "scratch": item.scratch,
    }


def _review(
    store: str,
    request: Request,
    target: Target,
    needs: tuple[Need, ...],
    pinned: tuple[Output, ...],
) -> Review:
    steps = tuple(item.producer for item in needs if item.producer)
    blockers = list(target.blockers)
    identity = dict(target.identity)
    if request.operation == "prepare":
        for key in ("model", "device", "endpoint", "release", "revision"):
            value = identity.get(key)
            if key == "revision":
                valid = type(value) is int and value > 0
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid:
                blockers.append(f"Missing or invalid profile {key}")
        if not target.estimate or target.estimate.fit not in ("fits", "warning"):
            blockers.append("Missing or unresolved capacity estimate")
    compatibility = target.compatibility
    if compatibility in ("unknown", "unsupported"):
        blockers.append(f"Compatibility {compatibility}: check model and runtime constraints")
    elif any(step.kind != "verify" for step in steps):
        compatibility = "preparation_required"
    for item in needs:
        if not item.producer and item.state not in (State.VERIFIED, State.DISABLED):
            blockers.append(f"{item.role}: {item.reason or item.state}. {item.remedy}".strip())
    claims = set(target.claims)
    for step in steps:
        claims.add(f"slot:{step.target}")
        if request.offline and "network" in step.access:
            blockers.append(f"Offline: missing {step.target}")
    budget = costs(needs)
    estimate = replace(target.estimate, peak_disk=budget.peak) if target.estimate else None
    facts: Options = (
        ("request", canonical(dict(request.options))),
        ("identity", canonical(dict(target.identity))),
        ("settings", canonical(dict(target.settings))),
        ("compatibility", compatibility),
        ("transfer_bytes", budget.transfer),
        ("peak_disk", budget.peak),
        ("additional_disk", budget.additional),
        ("estimate", canonical(asdict(estimate)) if estimate else None),
        ("resources", canonical([_breakdown(item) for item in needs])),
        ("inputs", canonical({p.key: [p.proof, p.producer] for p in pinned})),
    )
    return Review(
        store,
        request.operation,
        request.target,
        steps,
        facts,
        tuple(sorted(claims)),
        request.offline,
        tuple(blockers),
        target.warnings,
    )


def _completed(job: Job | None) -> dict[str, Options]:
    if job is None:
        return {}
    return {
        step.target: progress.outputs
        for step, progress in zip(job.review.steps, job.progress, strict=True)
        if progress.state == "succeeded"
    }


@dataclass(frozen=True, slots=True)
class Planner:
    store: str
    provider: Provider

    def plan(
        self,
        request: Request,
        *,
        approved: Review | None = None,
        job: Job | None = None,
        failed: tuple[Step, ...] | None = None,
    ) -> Review:
        verification_targets(request)
        target = self.provider.resolve(request)
        needs = ordered(target.needs)
        _validate(request, needs)
        planned = {s.target: s for s in approved.steps} if approved else {}
        completed = _completed(job)
        observed: dict[str, Output] = {}
        pinned: list[Output] = []
        projected: list[Need] = []
        for item in needs:
            resource = item
            step = item.producer
            if item.state == State.VERIFIED:
                output = Output(item.key, item.proof)
                observed[item.key] = output
                pinned.append(output)
            elif step and all(key in observed for key in step.requires):
                work = Work(step, tuple(observed[key] for key in step.requires))
                receipt = completed.get(item.key)
                result = None
                if receipt is not None or step.kind != "verify":
                    result = self.provider.inspect(work)
                if receipt is not None and (not result or result.receipt() != receipt):
                    raise Problem(Reason.CHANGED, "Completed output changed", item.key)
                if result:
                    work.require(result)
                    # Keep approved costs and slots stable across our own commits. Never pin
                    # an unproduced dependency of the original review to a new external output.
                    if receipt is not None:
                        observed[item.key] = result
                    elif item.key not in planned or not step.allow_reuse:
                        pinned.append(result)
                        observed[item.key] = result
                        resource = Need(item.role, item.key, State.VERIFIED, proof=result.proof)
            projected.append(resource)
        if failed is not None:
            selected = [item for item in projected if item.producer in failed]
            if not selected or len(selected) != len(failed):
                raise Problem(Reason.CHANGED, "Failed operation changed; review preparation")
            available = {output.key for output in pinned}
            if any(key not in available for step in failed for key in step.requires):
                raise Problem(Reason.BLOCKED, "A prerequisite needs a separate review")
            projected = [item for item in projected if not item.producer or item in selected]
        return _review(self.store, request, target, tuple(projected), tuple(pinned))

    def perform(self, job: Job, step: Step, intent: str, *, recover: bool = False) -> Options:
        work = _bind(job, step)
        if recover:
            result = self.provider.recover(work, intent)
        else:
            found = self.provider.inspect(work) if step.kind != "verify" else None
            if found is not None:
                if not step.allow_reuse:
                    raise Problem(Reason.CHANGED, "Reuse not approved", step.target)
                work.require(found)
                return found.receipt()
            result = self.provider.execute(work, intent)
        try:
            work.require(result)
            if self.provider.inspect(work) != result:
                raise Problem(Reason.CHANGED, "Output changed after execution", step.target)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Verify operation output", step.target) from exc
        return result.receipt()


def _bind(job: Job, step: Step) -> Work:
    """Recovery consumes the approved inputs and journal, not a newer profile revision."""
    raw = dict(job.review.facts).get("inputs")
    if not isinstance(raw, str):
        raise Problem(Reason.UNCERTAIN, "Missing approved inputs")
    pinned = document(raw.encode())
    completed = _completed(job)
    inputs = []
    for key in step.requires:
        if key in completed and key not in pinned:
            fields = dict(completed[key])
            proof, producer = fields.get("proof"), fields.get("producer")
            if (
                fields.get("slot") != key
                or not isinstance(proof, str)
                or not isinstance(producer, str)
            ):
                raise Problem(Reason.UNCERTAIN, "Inconsistent output slot", key)
        else:
            pair = pinned.get(key)
            if not isinstance(pair, list) or len(pair) != 2 or key in completed:
                raise Problem(Reason.UNCERTAIN, "Missing or conflicting producer", key)
            proof, producer = pair
            if not isinstance(proof, str) or not isinstance(producer, str):
                raise Problem(Reason.UNCERTAIN, "Invalid approved input", key)
        inputs.append(Output(key, proof, producer))
    return Work(step, tuple(inputs))
