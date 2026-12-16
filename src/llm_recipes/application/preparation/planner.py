"""Project a single pinned dependency graph into a review and exact producer bindings."""

from dataclasses import asdict, dataclass, replace

from llm_recipes.application.contracts import Job, Request
from llm_recipes.application.runtimes.bundles import check_reference
from llm_recipes.application.runtimes.starters import matches_registration
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Need, Output, State, Work, costs, ordered

from . import Provider, Target, verification_targets

_BUILD = frozenset({"pull-base", "build-image"})
_PREPARE = _BUILD | {"download", "pull-image", "convert", "verify"}


def _verification(step: Step, profile: str, assessed: Target) -> None:
    fields = dict(step.inputs)
    identity = dict(assessed.identity)
    port = fields.get("port")
    revision = fields.get("revision")
    if (
        fields.get("profile") != profile
        or fields.get("lifecycle") != "temporary"
        or step.allow_reuse
        or type(revision) is not int
        or revision <= 0
        or type(identity.get("revision")) is not int
        or type(port) is not int
        or not 1 <= port <= 65535
        or identity.get("endpoint") not in (f"localhost:{port}", f"127.0.0.1:{port}")
        or not {"docker", "gpu"}.issubset(step.access)
        or fields.get("settings") != canonical(dict(assessed.settings))
        or any(
            not fields.get(k) or fields[k] != identity.get(k)
            for k in ("model", "release", "revision", "device", "daemon")
        )
    ):
        raise Problem(Reason.CHANGED, "Verification does not match assessed profile", profile)


def _bundle_proof(request: Request, bundle: Need, manifest: object) -> str:
    if bundle.state == State.VERIFIED:
        return bundle.proof
    if (
        request.operation == "runtimes.build"
        and bundle.producer is not None
        and isinstance(manifest, str)
        and matches_registration(bundle.producer, request.target, manifest)
    ):
        return manifest
    raise Problem(Reason.INVALID, "Expected a verified bundle or its exact packaged producer")


def _build(request: Request, target: Target, needs: tuple[Need, ...]) -> None:
    builds = [n for n in needs if n.producer and n.producer.kind == "build-image"]
    pulls = [n for n in needs if n.producer and n.producer.kind == "pull-base"]
    if not builds and not pulls and request.operation != "runtimes.build":
        return
    if len(builds) != 1 or builds[0].role != "runtime" or not builds[0].producer:
        raise Problem(Reason.INVALID, "Expected one runtime build with its base images")
    step = builds[0].producer
    identity, fields = dict(target.identity), dict(step.inputs)
    bundles = [n for n in needs if n.role == "bundle"]
    if (
        len(bundles) != 1
        or bundles[0].key not in step.requires
        or identity.get("bundle") != _bundle_proof(request, bundles[0], fields.get("bundle"))
        or not isinstance(identity.get("daemon"), str)
        or not identity["daemon"]
        or fields.get("daemon") != identity["daemon"]
        or fields.get("bundle") != identity.get("bundle")
        or ("release" in identity and fields.get("release") != identity["release"])
        or (
            request.operation == "runtimes.build"
            and (not identity.get("release") or identity.get("release_id") != request.target)
        )
    ):
        raise Problem(Reason.INVALID, "Expected a pinned build closure and daemon", step.target)
    for base in pulls:
        pull = base.producer
        if (
            not pull
            or base.role != "base"
            or check_reference(base.key) not in step.requires
            or dict(pull.inputs).get("daemon") != identity["daemon"]
            or (bundles[0].producer is not None and needs.index(base) < needs.index(bundles[0]))
        ):
            raise Problem(Reason.INVALID, "Unbound base image", base.key)


def _require_inputs(step: Step, assessed: Target, needs: tuple[Need, ...]) -> None:
    selected = {n.key: n for n in ordered(assessed.needs) if n.state != State.DISABLED}
    used = set(step.requires)
    for need in reversed(needs):
        if need.key not in used:
            continue
        if need.key not in selected or canonical(asdict(need)) != canonical(
            asdict(selected[need.key])
        ):
            raise Problem(Reason.CHANGED, "Unexpected verification input", need.key)
        if need.producer:
            used.update(need.producer.requires)
    if used != selected.keys():
        raise Problem(Reason.CHANGED, "Incomplete verification inputs", step.target)


def _validate(
    request: Request, target: Target, needs: tuple[Need, ...], provider: Provider
) -> dict[str, Target]:
    expected = verification_targets(request)
    allowed = (
        _BUILD | {"register-packaged-bundle"} if request.operation == "runtimes.build" else _PREPARE
    )
    _build(request, target, needs)
    tests: dict[str, Target] = {}
    images = {
        item.key
        for item in needs
        if item.role == "runtime"
        and (
            item.state == State.VERIFIED
            or (item.producer and item.producer.kind in ("build-image", "pull-image"))
        )
    }
    for item in needs:
        step = item.producer
        if not step:
            continue
        if step.kind not in allowed:
            raise Problem(Reason.INVALID, "Effect outside requested operation", step.kind)
        if step.kind == "register-packaged-bundle" and item.role != "bundle":
            raise Problem(Reason.INVALID, "Expected the selected build bundle", step.target)
        upstream = step.kind in ("download", "pull-base", "pull-image")
        if step.kind == "build-image" and "sources" in dict(step.inputs):
            sources = dict(step.inputs)["sources"]
            if not isinstance(sources, str) or sources != dict(target.identity).get("sources"):
                raise Problem(Reason.INVALID, "Unbound build sources", step.target)
            declared = document(f'{{"sources":{sources}}}'.encode())["sources"]
            if not isinstance(declared, list) or not all(
                isinstance(url, str) and url.startswith("https://") for url in declared
            ):
                raise Problem(Reason.INVALID, "Expected explicit build sources", step.target)
            upstream = bool(declared)
        if (
            upstream != ("network" in step.access)
            or (step.kind in _BUILD | {"pull-image"} and "docker" not in step.access)
            or ("gpu" in step.access and step.kind not in ("verify", "convert"))
        ):
            raise Problem(Reason.INVALID, "Inconsistent preparation access", step.target)
        if step.kind == "verify":
            if len(images) != 1 or not images.issubset(step.requires):
                raise Problem(Reason.INVALID, "Verification requires one shared runtime image")
            profile = dict(step.inputs).get("profile")
            if not isinstance(profile, str) or profile not in expected or profile in tests:
                raise Problem(Reason.CHANGED, "Verification targets changed")
            assessed = provider.resolve(Request("prepare", profile, offline=request.offline))
            if profile == request.target:
                _verification(step, profile, target)
            elif any(
                dict(assessed.identity).get(k) != dict(target.identity).get(k)
                for k in ("daemon", "release", "bundle")
            ):
                raise Problem(Reason.CHANGED, "Requested test uses a different runtime", profile)
            _verification(step, profile, assessed)
            _require_inputs(step, assessed, needs)
            tests[profile] = assessed
    if tuple(sorted(tests)) != expected:
        raise Problem(Reason.CHANGED, "Verification targets changed")
    return tests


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
        **({"mounts": [asdict(m) for m in item.mounts]} if item.mounts else {}),
    }


def _review(
    store: str,
    request: Request,
    target: Target,
    needs: tuple[Need, ...],
    pinned: tuple[Output, ...],
    tests: dict[str, Target],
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
    for profile, assessed in tests.items():
        reasons = list(assessed.blockers)
        if assessed.compatibility in ("unknown", "unsupported"):
            reasons.append(
                f"Compatibility {assessed.compatibility}: check model and runtime constraints"
            )
        if not assessed.estimate or assessed.estimate.fit not in ("fits", "warning"):
            reasons.append("Missing or unresolved capacity estimate")
        for reason in reasons:
            if profile != request.target or reason not in blockers:
                blockers.append(f"{profile}: {reason}")
    for item in needs:
        if not item.producer and item.state not in (State.VERIFIED, State.DISABLED):
            blockers.append(f"{item.role}: {item.reason or item.state}. {item.remedy}".strip())
    claims = set(target.claims)
    warnings = list(target.warnings)
    verification: list[tuple[str, str]] = []
    estimates = [target.estimate] if target.estimate else []
    for step in steps:
        claims.add(f"slot:{step.target}")
        if step.kind == "download":
            claims.add(f"blob:{step.target}")
        if "gpu" in step.access:
            device = dict(step.inputs).get("device")
            if not isinstance(device, str) or not device.startswith("gpu:"):
                raise Problem(Reason.INVALID, "Missing exclusive GPU identity", step.target)
            claims.add(device)
        if step.kind == "verify":
            fields = dict(step.inputs)
            claims.add(f"port:{fields['port']}")
            profile = str(fields["profile"])
            assessed = tests[profile]
            claims.update(assessed.claims)
            if profile != request.target:
                warnings.extend(f"{profile}: {warning}" for warning in assessed.warnings)
            if assessed.estimate:
                estimates.append(assessed.estimate)
            verification.extend(
                (
                    (f"verify:{profile}:identity", canonical(dict(assessed.identity))),
                    (
                        f"verify:{profile}:estimate",
                        canonical(asdict(assessed.estimate)) if assessed.estimate else "null",
                    ),
                    (f"verify:{profile}:compatibility", assessed.compatibility),
                )
            )
        if request.offline and "network" in step.access:
            blockers.append(f"Offline: missing {step.target}")
    budget = costs(needs)
    if estimates and steps:
        peaks = [budget.peak, *(item.peak_disk for item in estimates)]
        peak = None if None in peaks else max(value for value in peaks if value is not None)
        baseline = sum(item.partial for item in needs)
        budget = replace(budget, peak=peak, additional=None if peak is None else peak - baseline)
    estimate = replace(target.estimate, peak_disk=budget.peak) if target.estimate else None
    if estimate and estimate.fit == "fits" and any(e.fit == "warning" for e in estimates):
        estimate = replace(estimate, fit="warning")
    if budget.peak is None:
        if "Unknown peak staging space" not in blockers:
            blockers.append("Unknown peak staging space")
        if estimate:
            estimate = replace(estimate, fit="unknown")
    facts: Options = (
        ("request", canonical(dict(request.options))),
        ("identity", canonical(dict(target.identity))),
        ("settings", canonical(dict(target.settings))),
        ("compatibility", compatibility),
        ("transfer_bytes", budget.transfer),
        ("peak_disk", budget.peak),
        ("additional_disk", budget.additional),
        ("estimate", canonical(asdict(estimate)) if estimate else None),
        *verification,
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
        tuple(warnings),
    )


def _completed(job: Job | None) -> dict[str, Options]:
    if job is None:
        return {}
    return {
        step.target: tuple(pair for pair in progress.outputs if pair[0] != "reused_by")
        for step, progress in zip(job.review.steps, job.progress, strict=True)
        if progress.state == "succeeded"
    }


def _projection(approved: Review, item: Need) -> Need:
    raw = dict(approved.facts).get("resources")
    if isinstance(raw, str):
        resources = document(b'{"resources":' + raw.encode() + b"}")["resources"]
        if isinstance(resources, list):
            for row in resources:
                if isinstance(row, dict) and row.get("key") == item.key:
                    return replace(
                        item,
                        state=State(row["state"]),
                        partial=row["partial"],
                        reason=row["reason"],
                        remedy=row["remedy"],
                        scratch=row["scratch"],
                    )
    raise Problem(Reason.CHANGED, "Missing approved resource", item.key)


def _retry(parent: Job, needs: list[Need], pinned: list[Output]) -> list[Need]:
    failed = {
        step.target: step
        for step, progress in zip(parent.review.steps, parent.progress, strict=True)
        if progress.state == "failed"
    }
    available = {output.key: output for output in pinned}
    selected = []
    for item in needs:
        step = item.producer
        if not step or item.key not in failed:
            continue
        if any(key not in available for key in step.requires):
            raise Problem(Reason.BLOCKED, "A prerequisite needs a separate review")
        proposed = Work(step, tuple(available[key] for key in step.requires))
        if proposed.identity != _bind(parent, failed[item.key]).identity:
            raise Problem(Reason.CHANGED, "Failed producer or its inputs changed", item.key)
        selected.append(item)
    if not selected or len(selected) != len(failed):
        raise Problem(Reason.CHANGED, "Failed operation changed; review preparation")
    return [item for item in needs if not item.producer or item in selected]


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
        failed_job: Job | None = None,
    ) -> Review:
        verification_targets(request)
        target = self.provider.resolve(request)
        needs = ordered(target.needs)
        tests = _validate(request, target, needs, self.provider)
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
                        if approved is not None:
                            resource = _projection(approved, item)
                    elif item.key not in planned or not step.allow_reuse:
                        pinned.append(result)
                        observed[item.key] = result
                        resource = Need(item.role, item.key, State.VERIFIED, proof=result.proof)
            projected.append(resource)
        if failed_job is not None:
            projected = _retry(failed_job, projected, pinned)
        return _review(self.store, request, target, tuple(projected), tuple(pinned), tests)

    def perform(self, job: Job, step: Step, intent: str, *, recover: bool = False) -> Options:
        work = _bind(job, step)
        if recover:
            progress = job.progress[job.review.steps.index(step)]
            if step.kind == "download" and "slot" in dict(progress.outputs):
                # Cancellation can arrive after publication replaces the staging journal.
                saved = self.provider.inspect(work)
                if saved is None or saved.receipt() != progress.outputs:
                    raise Problem(Reason.UNCERTAIN, "Check the published download", step.target)
                work.require(saved)
                return saved.receipt()
            result = self.provider.recover(work, intent)
        else:
            try:
                found = self.provider.inspect(work) if step.kind != "verify" else None
                if found is not None:
                    if not step.allow_reuse:
                        raise Problem(Reason.CHANGED, "Reuse not approved", step.target)
                    work.require(found)
                    return (*found.receipt(), ("reused_by", intent))
            except Problem as exc:
                if exc.reason == Reason.UNCERTAIN:
                    raise
                raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
            result = self.provider.execute(work=work, intent=intent)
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
