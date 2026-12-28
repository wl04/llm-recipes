"""Present profile projections separately from approved launch plans."""

from llm_recipes.application.profiles.workspace import Projection, Welcome
from llm_recipes.domain.capacity import Allocation
from llm_recipes.domain.contracts import canonical
from llm_recipes.tui.components.inventory import plain


def amount(value: int | None) -> str:
    if value is None:
        return "unknown"
    if value >= 1 << 30:
        return f"{value / (1 << 30):.2f} GiB"
    return f"{value:,} B"


def introductory(welcome: Welcome, *, wide: bool, roomy: bool, has_inputs: bool) -> str:
    memory = amount(welcome.memory)
    storage = f"{amount(welcome.free)} free"
    cards = [f"{plain(g.gfx)} · {amount(g.vram_bytes)}" for g in welcome.devices]
    gpu = cards[0] if cards else "Unavailable"
    if len(cards) > 1:
        lines = [f"Memory  {memory}     Storage  {storage}"]
        lines.extend(
            f"{plain(device.pci)}    {card} VRAM"
            for device, card in zip(welcome.devices, cards, strict=True)
        )
    elif wide:
        lines = [f"{'GPU':40}{'Memory':24}Storage", f"{gpu:40}{memory:24}{storage}"]
    elif has_inputs:
        lines = [f"GPU     {gpu}", f"Memory  {memory}     Storage  {storage}"]
    else:
        lines = [f"GPU       {gpu}", f"Memory    {memory}", f"Storage   {storage}"]
    if has_inputs:
        # Keep guidance visible above a long, scrollable GPU list.
        hint = "Next step: Choose a model and runtime to create your first profile."
        lines.insert(0 if len(cards) > 1 else len(lines), hint)
    gap = "\n\n" if roomy and len(cards) > 1 else "\n"
    return gap.join([*lines, *map(plain, welcome.blockers)])


def _total(items: tuple[Allocation, ...]) -> int | None:
    if not items or any(item.bytes is None for item in items):
        return None
    return sum(
        item.upper_bytes if item.upper_bytes is not None else item.bytes or 0 for item in items
    )


def gpu_total(view: Projection) -> int | None:
    allocations = view.plan.assessment.estimate.allocations
    return _total(tuple(a for a in allocations if a.device == view.hardware.claim))


def vram(view: Projection) -> str:
    capacity = amount(view.hardware.vram_bytes).replace(".00 GiB", " GiB")
    return f"Estimated VRAM {amount(gpu_total(view))} / {capacity}"


def exceeds_vram(view: Projection) -> bool:
    total = gpu_total(view)
    return total is not None and total > view.hardware.vram_bytes


def capacity_notice(view: Projection) -> str:
    projection = view.plan.assessment.estimate
    if projection.blockers:
        return f"Launch blocked: {projection.blockers[0]}"
    if exceeds_vram(view):
        return "Projected GPU use exceeds VRAM · not measured"
    if projection.warnings:
        return "Projected use · " + projection.warnings[0]
    return ""


def estimate(view: Projection) -> str:
    assessment = view.plan.assessment
    projection = assessment.estimate
    fit = assessment.compatibility
    settings = dict(assessment.configuration.effective)
    lines = [
        f"{fit.outcome.replace('_', ' ')} / {projection.fit} / context {settings.get('context')}"
    ]
    totals = [vram(view)]
    for device in (*assessment.selection.devices, "host"):
        items = tuple(a for a in projection.allocations if a.device == device)
        margin = _total(tuple(a for a in items if a.component == "safety"))
        label = "Host" if device == "host" else "GPU"
        total = f"{label} {amount(_total(items))}"
        if device == "host":
            totals.append(total)
        lines.append(f"{total} including safety {amount(margin)}")
    lines.append(f"Peak model staging: {amount(projection.peak_disk)} / image costs in Prepare")
    effects = [
        name
        for name, applies in (
            ("preparation", view.preparation),
            ("relaunch", view.restart),
            ("verification", view.verification),
        )
        if applies
    ]
    lines.append("Changes: " + (", ".join(effects) or "no execution changes"))
    for problem in (*fit.blockers, *projection.blockers):
        lines.append(f"Blocked: {problem}")
    lines.extend(f"Warning: {w}" for w in (*fit.warnings, *projection.warnings))
    ranking = assessment.rank()
    if ranking.eligible:
        lines[0] = f"Eligible: {lines[0]}"
    else:
        lines.insert(0, "Not recommended: " + "; ".join(ranking.excluded[0].reasons))
    summary = " · ".join(totals)
    if notice := capacity_notice(view):
        lines[:0] = [notice, summary]
    else:
        lines.insert(1, summary)
    if view.preset:
        lines.append("Compact: 2048 tokens for less cache; explicit overrides win.")
        for change in view.preset.differences:
            lines.append(f"Keep {change.key}: {change.value} instead of {change.suggested}")
    lines.append("Effective settings: " + canonical(settings))
    lines.extend(projection.assumptions)
    for a in projection.allocations:
        lines.append(f"{a.device} / {a.component}: {amount(a.bytes)} / {a.confidence} / {a.source}")
    lines.append("Runtime command preview only: " + canonical(view.plan.argv))
    return "\n".join(plain(line) for line in lines)
