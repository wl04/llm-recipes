"""Present verified public envelopes, never the native provider documents."""

from collections.abc import Iterator

from llm_recipes.application.catalog import Resource
from llm_recipes.domain.json_input import document
from llm_recipes.tui.components.inventory import plain


def _value(value: object) -> str:
    if isinstance(value, str | int | float) and value != "":
        return plain(value)
    return "unavailable"


def _names(values: object) -> str:
    if not isinstance(values, list):
        return "unavailable"
    return ", ".join(_value(value) for value in values) or "none"


def _metric(metric: object) -> str:
    if not isinstance(metric, dict):
        return "Metric unavailable"
    name = _value(metric.get("name"))
    value, count = metric.get("value"), metric.get("samples")
    if (
        type(value) not in (float, int)
        or type(count) is not int
        or count < 1
        or not all(isinstance(metric.get(k), str) and metric[k] for k in ("name", "unit", "source"))
    ):
        return f"{name}: unavailable"
    unit, source = plain(metric["unit"]), plain(metric["source"])
    samples = "1 sample" if count == 1 else f"{count} samples"
    return f"{name}: {value} {unit} / {samples} / {source}"


def _identity(identity: object) -> Iterator[str]:
    if not isinstance(identity, dict):
        return
    if warning := identity.get("telemetry_warning"):
        yield f"Telemetry warning: {_value(warning)}"
    for key in (
        "scope",
        "model",
        "device",
        "image",
        "instance",
        "endpoint",
        "service",
        "context",
        "telemetry_samples",
        "measurement_started_unix_ns",
    ):
        if key in identity:
            yield f"{key.replace('_', ' ').capitalize()}: {_value(identity[key])}"


def _failures(count: object, measured: bool) -> str:
    # Unconfirmed attempts also carry the Evidence default of zero.
    if type(count) is not int or count < 0 or (not count and not measured):
        return "unavailable"
    return str(count)


def evidence(report: Resource) -> str:
    envelope = document(report.payload.encode())
    result = envelope.get("result")
    schema = envelope.get("schema")
    if type(schema) is not int or schema != 1 or not isinstance(result, dict):
        return (
            f"Unrecognized report schema: {_value(schema)}\nMetrics unavailable\n"
            f"Report: {plain(report.id)}"
        )
    outcome = _value(result.get("outcome"))
    measured = outcome in ("partial", "complete")
    lines = [
        f"{_value(envelope.get('provider'))} {_value(envelope.get('version'))} / "
        f"preset: {_value(envelope.get('preset'))} / {outcome}",
        f"Requested: {_names(envelope.get('requested'))} / "
        f"Completed: {_names(result.get('completed'))}",
        f"Failures: {_failures(result.get('failures'), measured)} / "
        f"corpus: {_value(result.get('corpus'))} / native schema: {_value(result.get('schema'))}",
    ]
    if outcome == "unsupported" and result.get("schema") is not None:
        lines.append("Unrecognized native schema")
    elif outcome == "partial":
        lines.append("Incomplete evidence")
    metrics = result.get("metrics")
    if measured and isinstance(metrics, list) and metrics:
        lines.extend(_metric(metric) for metric in metrics)
    else:
        lines.append("Metrics unavailable")
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        lines.extend(f"Warning: {_value(warning)}" for warning in warnings)
    lines.extend(_identity(envelope.get("identity")))
    lines.extend(
        (
            f"Artifacts: {_names(envelope.get('artifacts'))}",
            f"Report: {plain(report.id)}",
            f"Receipt: {report.fingerprint}",
        )
    )
    return "\n".join(lines)
