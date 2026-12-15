"""Present the planner's ordered effects and evidence without recomputing policy."""

import json
from dataclasses import asdict
from difflib import unified_diff

from llm_recipes.domain.contracts import Review, Step, canonical
from llm_recipes.tui.components.inventory import plain


def size(value: object) -> str:
    return f"{value} B" if type(value) is int else "unknown"


def step_summary(index: int, step: Step) -> str:
    access = f" / access: {', '.join(step.access)}" if step.access else ""
    reuse = " / reuse allowed" if step.allow_reuse else ""
    return plain(f"{index}. {step.kind}: {step.target} / {size(step.size)}{access}{reuse}")


def summary(review: Review, retry: bool) -> str:
    facts = dict(review.facts)
    lines = [plain(f"{review.operation}: {review.target}")]
    if retry:
        lines.append("Only confirmed failures will run. Completed steps are excluded.")
    if review.offline:
        lines.append("Offline")
    lines.extend(plain(f"Blocked: {reason}") for reason in review.blockers)
    lines.extend(plain(f"Warning: {warning}") for warning in review.warnings)
    if "compatibility" in facts:
        lines.append(plain(f"Compatibility: {facts['compatibility']}"))
    if "transfer_bytes" in facts or "peak_disk" in facts:
        lines.append(
            f"Transfer: {size(facts.get('transfer_bytes'))} / "
            f"Peak disk: {size(facts.get('peak_disk'))}"
        )
    lines.extend(step_summary(i, step) for i, step in enumerate(review.steps, 1))
    return "\n".join(lines)


def fact_text(key: str, value: object) -> str:
    if key in ("resources", "estimate", "settings") and isinstance(value, str):
        try:
            parsed: object = json.loads(value)
        except ValueError, RecursionError:
            return plain(f"{key}: {value}")
        if (
            key == "resources"
            and isinstance(parsed, list)
            and all(isinstance(entry, dict) for entry in parsed)
        ):
            return "Resources:\n" + "\n".join(
                plain(
                    f"{entry.get('role')}: {entry.get('key')} / {entry.get('state')} / "
                    f"{size(entry.get('bytes'))} / {entry.get('reason')} / {entry.get('remedy')}"
                )
                for entry in parsed
            )
        return f"{key.title()}:\n" + json.dumps(parsed, indent=2)
    return plain(f"{key}: {canonical(value)}")


def details(review: Review) -> str:
    lines = [fact_text(key, value) for key, value in review.facts]
    for index, step in enumerate(review.steps, 1):
        lines.append(step_summary(index, step))
        lines.extend(plain(f"  Requires: {label}") for label in step.requires)
        lines.extend(plain(f"  {key}: {canonical(value)}") for key, value in step.inputs)
    lines.extend(plain(f"Claim: {claim}") for claim in review.claims)
    lines.extend((plain(f"Store: {review.store}"), f"Schema: {review.schema}", review.digest))
    return "\n".join(lines)


def material(review: Review) -> list[str]:
    return [
        *(
            f"Step {i} / {key}: {canonical(value)}"
            for i, step in enumerate(review.steps, 1)
            for key, value in asdict(step).items()
        ),
        *(f"{canonical(key)}: {canonical(value)}" for key, value in review.facts),
        f"Offline: {review.offline}",
        f"Claims: {canonical(review.claims)}",
        f"Blockers: {canonical(review.blockers)}",
    ]


def difference(previous: Review, review: Review) -> str:
    changes = unified_diff(material(previous), material(review), n=0, lineterm="")
    lines = [line for line in changes if line.startswith(("+", "-"))][2:]
    return "Review changed (- previous, + proposed)\n" + "\n".join(lines)
