"""Present ordered effects and evidence without recomputing preparation policy."""

import json
from dataclasses import asdict, dataclass
from difflib import unified_diff

from llm_recipes.application.profiles.inventory import preparation_revision
from llm_recipes.application.runtimes.docker_build import PROVISIONING_WARNINGS, build_flags
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.domain.contracts import Options, Review, Step, canonical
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


@dataclass(frozen=True)
class BuildReadiness:
    strategy: str
    daemon: str
    inputs: str
    state: str
    status: str


def build_readiness(review: Review) -> BuildReadiness:
    facts = dict(review.facts)
    identity = _unpack("identity", facts.get("identity"))
    daemon = (identity.get("daemon") if isinstance(identity, dict) else None) or "not confirmed"
    reuse = not review.steps and not review.blockers
    strategy = "Reuse verified image" if reuse else "Build locally"
    if review.blockers:
        blocker = review.blockers[0]
        missing_base = any(step.kind == "pull-base" for step in review.steps)
        if blocker.startswith("Offline:") and missing_base:
            blocker = "Offline: pinned base download required"
        status = blocker
    elif reuse:
        status = "No build required"
    elif any(step.kind == "pull-base" for step in review.steps):
        status = "Pinned base required"
    elif any("network" in step.access for step in review.steps):
        status = "Build needs network access"
    else:
        status = "No network access planned"
    state = "Blocked" if review.blockers else "Status" if reuse else "Network"
    inputs = "Verified image" if reuse else "Not confirmed"
    if any(step.kind == "register-packaged-bundle" for step in review.steps):
        inputs = "Verified package"
    elif any(step.kind == "build-image" for step in review.steps):
        inputs = "Registered bundle"
    return BuildReadiness(strategy, plain(daemon), inputs, state, plain(status))


BUILD_EFFECTS = {
    "register-packaged-bundle": "Register the verified package",
    "pull-base": "Download the missing pinned base",
    "build-image": "Build and install the image locally",
}


def build_route(review: Review) -> str | None:
    route = _build_engine(review).get("route")
    return route if isinstance(route, str) else None


def build_daemon(review: Review) -> str:
    engine = _build_engine(review)
    daemon = engine.get("daemon")
    return daemon if isinstance(daemon, str) else "unconfirmed"


def _build_engine(review: Review) -> dict[str, object]:
    identity = _unpack("identity", dict(review.facts).get("identity"))
    engine = _unpack("identity", identity.get("engine")) if isinstance(identity, dict) else None
    return engine if isinstance(engine, dict) else {}


def build_delta(previous: Review, current: Review) -> tuple[str, ...]:
    prior_kinds = {step.kind for step in previous.steps}
    current_kinds = {step.kind for step in current.steps}
    added = [
        BUILD_EFFECTS.get(step.kind, step.kind)
        for step in current.steps
        if step.kind not in prior_kinds
    ]
    removed = [
        BUILD_EFFECTS.get(step.kind, step.kind)
        for step in previous.steps
        if step.kind not in current_kinds
    ]
    changes = [f"Removed: {', '.join(removed)}"] if removed else []
    if added:
        changes.append(f"Added: {', '.join(added)}")
    old_engine, new_engine = _build_engine(previous), _build_engine(current)
    old_facts, new_facts = dict(previous.facts), dict(current.facts)
    pairs = (
        ("Docker daemon", old_engine.get("daemon"), new_engine.get("daemon")),
        ("Docker access", old_engine.get("route"), new_engine.get("route")),
        ("Docker version", old_engine.get("version"), new_engine.get("version")),
        ("Disk peak", _disk(old_facts.get("peak_disk")), _disk(new_facts.get("peak_disk"))),
        (
            "Download size",
            size(old_facts.get("transfer_bytes")),
            size(new_facts.get("transfer_bytes")),
        ),
        ("Network", _network(previous), _network(current)),
    )
    changes.extend(
        f"{label}: {before or 'unknown'} → {after or 'unknown'}"
        for label, before, after in pairs
        if before != after
    )
    return tuple(map(plain, changes)) or ("Other reviewed inputs changed. See Details.",)


def _disk(value: object) -> str:
    if type(value) is int and value >= 1 << 30:
        gib = f"{value / (1 << 30):,.2f}".removesuffix(".00")
        return f"~{gib} GiB"
    return size(value)


def _network(review: Review) -> str:
    if any("network" in step.access for step in review.steps):
        return "required"
    return "not planned"


@dataclass(frozen=True)
class DecisionPanels:
    caption: str
    effects: tuple[str, ...]
    mode: str
    disk: str
    transfer: str
    docker: str
    allowed: bool
    recheck: str


def _amount(count: int, *, upper: bool = False) -> str:
    for unit, label in ((1 << 40, "TiB"), (1 << 30, "GiB"), (1 << 20, "MiB"), (1024, "KiB")):
        if count >= unit:
            if upper:
                hundredths = (count * 100 + unit - 1) // unit
                return f"{hundredths / 100:g} {label}"
            return f"{count / unit:.1f}".removesuffix(".0") + f" {label}"
    return size(count)


def _download(preview: BuildPreview) -> str:
    steps = preview.review.steps
    if not any("network" in step.access for step in steps):
        return "No network transfer planned"
    extra = any("network" in step.access and step.kind != "pull-base" for step in steps)
    if not any(step.kind == "pull-base" for step in steps):
        return "No base pull · build downloads unknown"
    if not preview.download:
        if extra:
            return "Base metadata missing · build downloads unknown"
        return "Base size unavailable · no verified metadata"
    base = f"Base up to {_amount(preview.download.remaining, upper=True)}"
    return base + (" · build downloads unknown" if extra else "")


def _free(preview: BuildPreview, peak: object) -> str:
    capacity = preview.capacity
    docker, images = capacity.docker, capacity.containerd
    if docker is not None and capacity.layout in ("shared", "docker"):
        free = f"{_amount(docker)} free"
        if type(peak) is int and docker < peak:
            return f"{free} · Below allowance"
        return free + (" (shared)" if capacity.layout == "shared" else " (Docker)")
    if docker is None and images is None:
        return "cannot verify free space"
    roots = _amount(docker) if docker is not None else "unknown"
    layers = _amount(images) if images is not None else "unknown"
    return f"Docker {roots} / containerd {layers} free"


def _build_disk(preview: BuildPreview) -> str:
    review = preview.review
    if not any(step.kind in ("pull-base", "build-image") for step in review.steps):
        return "No build planned"
    peak = dict(review.facts).get("peak_disk")
    allowance = f"{_disk(peak)} peak allowance"
    free = _free(preview, peak)
    # At 80 columns the value has 60 cells beside its label. Keep each size with its unit.
    compact = f"{allowance} · {free}"
    return compact if len(compact) <= 60 else f"{allowance}\n{free}"


def build_panels(preview: BuildPreview) -> DecisionPanels:
    review = preview.review
    facts = dict(review.facts)
    identity = _unpack("identity", facts.get("identity"))
    route = build_route(review)
    changes = [
        f"{index}   {plain(BUILD_EFFECTS.get(step.kind, step.kind))}"
        for index, step in enumerate(review.steps, 1)
    ]
    if not review.steps:
        changes.append("No work proposed" if review.blockers else "Reuse the verified image")
    mode = identity.get("build_mode") if isinstance(identity, dict) else None
    allowed = route in ("direct", "cached")
    return DecisionPanels(
        caption=f"Changes on {plain(build_daemon(review))}",
        effects=tuple(changes),
        mode=plain(mode) if review.steps and isinstance(mode, str) else "",
        disk=_build_disk(preview),
        transfer=_download(preview),
        docker="Allowed now · can expire" if allowed else "Access not confirmed",
        allowed=allowed,
        recheck=f"{str(route).title()} · rechecked at execution"
        if allowed
        else "Rechecked at execution",
    )


def preparation_target(review: Review) -> str | None:
    revision = preparation_revision(review)
    return plain(f"Prepare {review.target}  /  r{revision}") if revision is not None else None


def preparation_step(step: Step) -> str:
    if step.kind == "convert":
        role = dict(step.inputs).get("role")
        return {"pack": "Convert model", "projector": "Convert projector"}.get(
            str(role), "Convert asset"
        )
    return {
        "pull-base": "Download base",
        "pull-image": "Download image",
        "build-image": "Build image",
        "download": "Download asset",
        "verify": f"Verify {step.target}",
    }.get(step.kind, step.kind)


def _gpu_at_start(device: object, allocations: list[dict[str, object]]) -> str:
    if not isinstance(device, str) or not device.startswith("gpu:"):
        return "unknown"
    amounts: list[int] = []
    for allocation in allocations:
        if allocation.get("device") != device:
            continue
        upper = allocation.get("upper_bytes")
        amount = allocation.get("bytes") if upper is None else upper
        if not allocation.get("fresh", True) or type(amount) is not int or amount < 0:
            return "unknown"
        amounts.append(amount)
    return _disk(sum(amounts)) if amounts else "unknown"


def _preparation_device(review: Review) -> tuple[str, str]:
    identity = _unpack("identity", dict(review.facts).get("identity"))
    device = identity.get("device") if isinstance(identity, dict) else None
    if not isinstance(device, str) or not device:
        return "unknown", "unknown"
    return device, device_label(device)


def device_label(device: str) -> str:
    kind, _, address = device.partition(":")
    host, _, pci = address.partition(":")
    if kind == "gpu" and len(host) > 12 and pci:
        return f"gpu:{host[:8]}…:{pci}"
    return device


def preparation_notices(review: Review, notices: list[str]) -> str:
    device, label = _preparation_device(review)
    warnings = [plain(f"Warning: {w}") for w in review.warnings if w not in PROVISIONING_WARNINGS]
    if any(w in PROVISIONING_WARNINGS for w in review.warnings) and any(
        step.kind in ("pull-base", "build-image") for step in review.steps
    ):
        warnings.append("Docker disk use may be higher. See Details for build assumptions.")
    return "\n".join((*notices, *warnings)).replace(plain(device), plain(label))


def preparation_panels(review: Review) -> DecisionPanels:
    facts = dict(review.facts)
    engine = _build_engine(review)
    route = engine.get("route")
    estimate = _unpack("estimate", facts.get("estimate"))
    memory = estimate.get("fit", "unknown") if isinstance(estimate, dict) else "unknown"
    raw_allocations = estimate.get("allocations") if isinstance(estimate, dict) else None
    allocations = (
        [item for item in raw_allocations if isinstance(item, dict)]
        if isinstance(raw_allocations, list)
        else []
    )
    cpu_projector = any(
        item.get("component") == "vision" and item.get("source") == "Q8_0 CPU projector"
        for item in allocations
    )
    choices = tuple(
        f"{i}   {plain(preparation_step(step))}"
        + (
            " → Q8_0 CPU projector"
            if cpu_projector and dict(step.inputs).get("role") == "projector"
            else ""
        )
        + (" · GPU access" if "gpu" in step.access else "")
        for i, step in enumerate(review.steps, 1)
    )

    device, label = _preparation_device(review)
    gpu = _gpu_at_start(device, allocations)
    resources = _unpack("resources", facts.get("resources"))
    verified = (
        [
            role
            for item in resources
            if isinstance(item, dict)
            and item.get("state") == "verified"
            and isinstance(role := item.get("role"), str)
        ]
        if isinstance(resources, list)
        else []
    )
    conversions = verified.count("conversion")
    reuse = [
        label
        for role, label in (
            ("runtime", "runtime image"),
            ("conversion", "conversion" if conversions == 1 else f"{conversions} conversions"),
            ("model", "model"),
            ("projector", "projector source"),
            ("draft", "draft"),
            ("mtp", "MTP"),
        )
        if role in verified
    ]
    if reuse:
        choices += ("Reuse verified " + ", ".join(reuse),)
    return DecisionPanels(
        caption="Changes",
        effects=choices or ("No work proposed",),
        mode=f"GPU at start: {gpu} ({plain(memory)}) · Verification: "
        + ("included above" if any(s.kind == "verify" for s in review.steps) else "none selected"),
        disk=f"{_disk(facts.get('peak_disk'))} · additional {_disk(facts.get('additional_disk'))}",
        transfer=f"Size {size(facts.get('transfer_bytes'))} · network {_network(review)}",
        docker=plain(f"{engine.get('daemon') or 'Unknown daemon'} · {route or 'access unknown'}"),
        allowed=route in ("direct", "cached"),
        recheck=f"GPU: {plain(label)}",
    )


def preparation_delta(previous: Review, current: Review) -> tuple[str, ...]:
    before, after = dict(previous.facts), dict(current.facts)
    changes = [
        f"{label}: {render(before.get(key))} → {render(after.get(key))}"
        for key, label, render in (
            ("peak_disk", "Disk peak", _disk),
            ("additional_disk", "Additional disk", _disk),
            ("transfer_bytes", "Download size", size),
        )
        if before.get(key) != after.get(key)
    ]
    if previous.steps != current.steps:
        changes.append("Approved steps or inputs changed")
    for key, label in (
        ("identity", "Target or hardware"),
        ("resources", "Required or verified assets"),
        ("estimate", "Capacity estimate"),
    ):
        if before.get(key) != after.get(key):
            changes.append(f"{label} changed")
    return tuple(changes) or ("Other reviewed inputs changed. See Details.",)


def build_details(preview: BuildPreview, platform: str) -> tuple[tuple[str, ...], str]:
    review = preview.review
    facts = dict(review.facts)
    identity = _unpack("identity", facts.get("identity"))
    resources = _unpack("resources", facts.get("resources"))
    lines: list[str] = []
    if isinstance(identity, dict) and isinstance(bundle := identity.get("bundle"), str):
        lines.extend(("Bundle SHA-256:", bundle))
    if isinstance(resources, list):
        for item in resources:
            if isinstance(item, dict) and item.get("role") == "base":
                reference = item.get("key")
                if isinstance(reference, str):
                    _, separator, digest = reference.partition("@sha256:")
                    lines.extend(("Pinned base SHA-256:", digest) if separator else (reference,))
    build = next((step for step in review.steps if step.kind == "build-image"), None)
    if build:
        lines.append("Context   Verified package · worker resolves path and labels")
    peak = facts.get("peak_disk")
    lines.extend(
        (
            f"Docker    {build_daemon(review)} · {platform or 'platform not recorded'}",
            f"Peak      {size(peak)} allowance · {_free(preview, peak)}"
            if build
            else "Disk      No build planned",
        )
    )
    if build:
        flags = " ".join(build_flags(network="network" in build.access))
        lines.append(f"Flags     {flags}")
    lines.append(f"Download  {_download(preview)}")
    notes: list[str] = []
    if build:
        capacity = preview.capacity
        if capacity.layout == "separate":
            notes.append("Separate Docker and containerd filesystems. The peak split is unknown.")
        elif capacity.layout == "unknown" or capacity.docker is None:
            notes.append("Free space unknown where storage paths cannot be verified or read.")
        if (estimate := preview.download) and estimate.full:
            notes.extend(
                (
                    f"Compressed base layers: {estimate.full} B total; "
                    f"up to {estimate.remaining} B remaining.",
                    "Other cached layers may reduce the transfer. Excludes build downloads.",
                )
            )
    notes.extend(f"Blocked: {plain(reason)}" for reason in review.blockers)
    notes.extend(f"Warning: {plain(warning)}" for warning in review.warnings)
    return tuple(map(plain, lines)), "\n".join((*notes, "", details(review)))


def summary(review: Review, retry: bool) -> str:
    facts = dict(review.facts)
    lines = [plain(f"{review.operation}: {review.target}")]
    if review.operation == "runtimes.build":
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


def details(review: Review, *, supplemental: Options = ()) -> str:
    facts = dict(review.facts)
    first = ("resources", "identity", "settings", "estimate")
    lines = [fact_text(key, value) for key, value in supplemental]
    lines.extend(fact_text(key, facts[key]) for key in first if key in facts)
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
