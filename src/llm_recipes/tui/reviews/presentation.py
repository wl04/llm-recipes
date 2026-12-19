"""Present ordered effects and evidence without recomputing preparation policy."""

import json
from dataclasses import asdict
from difflib import unified_diff

from llm_recipes.domain.contracts import Review, Step, canonical
from llm_recipes.tui.components.inventory import plain

_STRUCTURED = ("identity", "request", "inputs", "settings", "resources", "estimate")


def size(value: object) -> str:
    return f"{value} B" if type(value) is int else "unknown"


def _unpack(key: str, value: object) -> object:
    field = key.rsplit(":", 1)[-1] if key.startswith("verify:") else key
    if field in _STRUCTURED and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError, RecursionError:
            pass
    return value


def step_summary(index: int, step: Step) -> str:
    access = f" / access: {', '.join(step.access)}" if step.access else ""
    reuse = " / reuse allowed" if step.allow_reuse else ""
    fields = dict(step.inputs)
    lifecycle = ""
    if step.kind == "cleanup":
        label = f"{fields.get('kind')}: {fields.get('label')}"
        references = fields.get("references")
        suffix = f" / references: {references}" if references and references != "[]" else ""
        return plain(f"{index}. {label} / {step.target} / {size(step.size)}{access}{suffix}")
    if step.kind == "verify":
        lifecycle = f" / {fields.get('lifecycle')} service on port {fields.get('port')}"
    return plain(
        f"{index}. {step.kind}: {step.target} / {size(step.size)}{access}{reuse}{lifecycle}"
    )


def build_readiness(review: Review) -> str:
    facts = dict(review.facts)
    identity = _unpack("identity", facts.get("identity"))
    daemon = (identity.get("daemon") if isinstance(identity, dict) else None) or "not confirmed"
    reuse = not review.steps and not review.blockers
    strategy = "Reuse verified image" if reuse else "Build locally"
    transfer = size(0 if reuse else facts.get("transfer_bytes"))
    disk = size(0 if reuse else facts.get("peak_disk"))
    if review.blockers:
        status = f"Blocked: {review.blockers[0]}"
    elif reuse:
        status = "No build required"
    elif any(step.kind == "pull-base" for step in review.steps):
        status = "Pinned base download required"
    elif any("network" in step.access for step in review.steps):
        status = "Build needs network access"
    else:
        status = "No network access planned"
    costs = f"Transfer: {transfer} / Peak disk: {disk}"
    return "\n".join(map(plain, (f"{strategy} / Docker: {daemon}", costs, status)))


def summary(review: Review, retry: bool) -> str:
    facts = dict(review.facts)
    lines = [plain(f"{review.operation}: {review.target}")]
    if review.operation == "instances.start":
        lines.extend(
            (
                plain(f"127.0.0.1:{facts.get('port')} / API model: {facts.get('served_id')}"),
                plain(f"Device: {facts.get('device')} / daemon: {facts.get('daemon')}"),
                plain(f"Image: {facts.get('image')}"),
                plain(f"Settings: {facts.get('settings')}"),
                "Start does not verify inference. Check API readiness in Instances.",
            )
        )
    elif review.operation == "runtimes.build":
        identity = _unpack("identity", facts.get("identity"))
        if isinstance(identity, dict):
            engine = _unpack("identity", identity.get("engine"))
            if isinstance(engine, dict):
                lines.append(
                    plain(f"Docker: {engine.get('daemon')} / access: {engine.get('route')}")
                )
        if isinstance(identity, dict) and isinstance(mode := identity.get("build_mode"), str):
            lines.append(plain(mode))
            resources = _unpack("resources", facts.get("resources"))
            if isinstance(resources, list):
                lines.extend(
                    plain(f"Pinned base: {resource['key']}")
                    for resource in resources
                    if isinstance(resource, dict)
                    and resource.get("role") == "base"
                    and isinstance(resource.get("key"), str)
                )
            lines.append(plain(f"Bundle SHA-256: {identity.get('bundle')}"))
    elif review.operation == "cleanup":
        lines.append(
            plain(
                f"{facts.get('count')} selected / Reclaimable: "
                f"{size(facts.get('reclaimable_bytes'))}"
            )
        )
    elif review.operation == "instances.verify":
        lines.insert(0, "Functional check, not a benchmark. The existing service stays running.")
        lines.append(plain(f"Check advertised model and chat inference: {facts.get('served_id')}"))
    elif review.operation == "benchmark" and review.steps:
        inputs = dict(review.steps[0].inputs)
        lines = [
            plain(f"{facts.get('provider')} {facts.get('version')} / {facts.get('preset')}"),
            plain(f"Load: {facts.get('load')} / Duration: unknown"),
            plain(f"Model: {facts.get('model')} / Context: {facts.get('context')}"),
            plain(f"GPU: {inputs.get('device')} / {facts.get('url')}"),
            plain(f"Report: {facts.get('report')}"),
            *lines,
        ]
    elif review.operation == "benchmark.install" and review.steps:
        inputs = dict(review.steps[0].inputs)
        lines.extend(
            plain(f"{name.title()}: {inputs[name]}")
            for name in ("destination", "version", "license", "effect", "policy")
            if name in inputs
        )
        lines.append("Executes version and help probes only. No inference or benchmark.")
    if retry:
        lines.append("Only confirmed failures will run. Completed steps are excluded.")
    if review.offline:
        lines.append("Offline")
    lines.extend(plain(f"Blocked: {reason}") for reason in review.blockers)
    lines.extend(plain(f"Warning: {warning}") for warning in review.warnings)
    if "compatibility" in facts:
        status = str(facts["compatibility"]).replace("_", " ")
        lines.append(plain(f"Compatibility: {status}"))
    if "transfer_bytes" in facts or "peak_disk" in facts:
        lines.append(
            f"Transfer: {size(facts.get('transfer_bytes'))} / "
            f"Peak disk: {size(facts.get('peak_disk'))}"
        )
    estimate = _unpack("estimate", facts.get("estimate"))
    costs = []
    if "additional_disk" in facts:
        costs.append(f"Additional disk: {size(facts['additional_disk'])}")
    if isinstance(estimate, dict):
        costs.append(plain(f"Memory: {estimate.get('fit', 'unknown')}"))
    if costs:
        lines.append(" / ".join(costs))
    lines.extend(step_summary(i, step) for i, step in enumerate(review.steps, 1))
    return "\n".join(lines)


def _resource(entry: dict[str, object]) -> str:
    parts = [f"{entry.get('role')}: {entry.get('key')}", str(entry.get("state"))]
    if entry.get("bytes") is not None or entry.get("state") not in ("verified", "disabled"):
        parts.append(size(entry.get("bytes")))
    for name in ("partial", "scratch"):
        if name in entry and entry[name] != 0:
            parts.append(f"{name}: {size(entry[name])}")
    parts.extend(str(entry[key]) for key in ("reason", "remedy") if entry.get(key))
    lines = [plain(" / ".join(parts))]
    mounts = entry.get("mounts")
    if isinstance(mounts, list):
        for mount in mounts:
            if isinstance(mount, dict):
                slot = f" / slot: {mount['slot']}" if mount.get("slot") else ""
                lines.append(
                    plain(
                        f"  {mount.get('source')} → {mount.get('target')} "
                        f"({mount.get('access')}){slot}"
                    )
                )
    return "\n".join(lines)


def _allocation(entry: dict[str, object]) -> str:
    amount = size(entry.get("bytes"))
    if entry.get("upper_bytes") is not None:
        amount += " to " + size(entry["upper_bytes"])
    parts = [f"{entry.get('device')} / {entry.get('component')}: {amount}"]
    parts.extend(str(entry[k]) for k in ("confidence", "source") if entry.get(k))
    if not entry.get("fresh", True):
        parts.append("stale")
    for key in ("shared_id", "calibration"):
        if entry.get(key):
            parts.append(f"{key}: {entry[key]}")
    return plain(" / ".join(parts))


def fact_text(key: str, value: object) -> str:
    parsed = _unpack(key, value)
    heading = key.title()
    if key.startswith("verify:"):
        profile, _, field = key.removeprefix("verify:").rpartition(":")
        heading = f"Verify {profile} / {field.title()}"
    lines = [plain(f"{heading}:")]
    if key == "resources" and isinstance(parsed, list) and all(isinstance(r, dict) for r in parsed):
        lines.extend(_resource(entry) for entry in parsed)
    elif isinstance(parsed, dict):
        for name, item in parsed.items():
            if (
                name == "allocations"
                and isinstance(item, list)
                and all(isinstance(a, dict) for a in item)
            ):
                lines.extend(_allocation(a) for a in item)
            elif isinstance(item, list) and name in ("assumptions", "recommendations"):
                lines.extend(plain(f"  {text}") for text in item)
            else:
                unquoted = isinstance(item, str) and key != "settings"
                lines.append(plain(f"  {name}: {item if unquoted else canonical(item)}"))
    else:
        return plain(f"{key}: {canonical(value)}")
    return "\n".join(lines)


def details(review: Review) -> str:
    facts = dict(review.facts)
    first = ("resources", "identity", "settings", "estimate")
    lines = [fact_text(key, facts[key]) for key in first if key in facts]
    lines.extend(fact_text(key, value) for key, value in review.facts if key not in first)
    for index, step in enumerate(review.steps, 1):
        lines.append(step_summary(index, step))
        lines.extend(plain(f"  Requires: {label}") for label in step.requires)
        lines.extend(fact_text(key, value) for key, value in step.inputs)
    lines.extend(plain(f"Claim: {claim}") for claim in review.claims)
    lines.extend((plain(f"Store: {review.store}"), f"Schema: {review.schema}", review.digest))
    return "\n".join(lines)


def material(review: Review) -> list[str]:
    lines = [
        f"Step {i} / {key}: {canonical(value)}"
        for i, step in enumerate(review.steps, 1)
        for key, value in asdict(step).items()
    ]
    for key, raw in review.facts:
        value = _unpack(key, raw)
        if isinstance(value, dict) and value:
            lines.extend(plain(f"{key}.{name}: {canonical(item)}") for name, item in value.items())
        else:
            lines.append(plain(f"{key}: {canonical(value)}"))
    return [
        *lines,
        f"Schema: {review.schema}",
        f"Offline: {review.offline}",
        f"Claims: {canonical(review.claims)}",
        f"Blockers: {canonical(review.blockers)}",
    ]


def difference(previous: Review, review: Review) -> str:
    changes = unified_diff(material(previous), material(review), n=0, lineterm="")
    lines = [line for line in changes if line.startswith(("+", "-"))][2:]
    return "Review changed (- previous, + proposed)\n" + "\n".join(lines)
