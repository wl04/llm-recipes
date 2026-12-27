"""Present service and verification evidence for one observed launch."""

from llm_recipes.application.contracts import Row
from llm_recipes.tui.components.inventory import plain


def container_state(row: Row) -> str:
    # Only a running container reaches the service readiness probe.
    if row.state in {"Ready", "Starting", "Model mismatch", "Startup timeout", "API not ready"}:
        return "Running"
    return plain(row.state)


def inference_verification(row: Row) -> str:
    facts = dict(row.details)
    current = row.state == "Ready" and "connect" in row.actions
    result = facts.get("inference" if current else "historical_inference")
    if not isinstance(result, str) or result not in ("passed", "failed", "mixed"):
        return "Unknown"
    return result.title() if current else f"Unknown (previous: {result.title()})"
