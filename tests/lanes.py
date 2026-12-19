"""Opt-in pytest plugin for the complete CPU gate. Ordinary focused pytest runs are unchanged."""

from collections import Counter

import pytest

TUI = ("tui-services", "tui-resources", "tui-controls")
LANES = ("fast", "integration", *TUI, "layout", "distribution")
MARKERS = {"policy": "fast", "layout": "layout", "integration": "integration"}

# Whole modules with a different purpose from their neighbors. Use markers for mixed modules.
FAST_MODULES = {
    "test_boundaries.py",
    "test_discovery.py",
    "test_gate.py",
    "test_reset_launcher.py",
    "test_ui_preview.py",
    "adapters/radiance/test_adapter.py",
    "adapters/radiance/test_assessment.py",
    "adapters/strata/test_assessment.py",
    "adapters/strata/test_dockerfile.py",
    "adapters/strata/test_mtp.py",
    "benchmarks/test_betterbench.py",
    "contracts/test_ingress.py",
    "contracts/test_interfaces.py",
    "contracts/test_recovery.py",
    "contracts/test_review.py",
    "contracts/test_validation.py",
    "preparation/test_assessment.py",
    "preparation/test_graph.py",
    "preparation/test_impact.py",
    "preparation/test_planner.py",
    "runtimes/test_updates.py",
    "tui/results/test_presentation.py",
    "tui/reviews/test_evidence.py",
    "tui/shell/test_performance_routes.py",
    "tui/shell/test_registry.py",
    "tui/shell/test_validation.py",
}


def purpose(item: pytest.Item) -> str:
    """Resolve each case once, independently of parameter order and representation."""
    marks = [MARKERS[mark.name] for mark in item.iter_markers() if mark.name in MARKERS]
    if len(marks) > 1:
        raise pytest.UsageError(f"Conflicting purposes: {item.nodeid}")
    if marks:
        return marks[0]

    path = item.path.relative_to(item.config.rootpath / "tests")
    if path.as_posix() in FAST_MODULES:
        return "fast"
    match path.parts:
        case ["planning", *_]:
            return "fast"
        case ["releases", *_]:
            return "distribution"
        case ["tui", "shell", "test_resize.py"] | ["tui", "test_screenshots.py"]:
            return "layout"
        case ["tui", "benchmark", "test_descriptor.py"] | ["tui", "manage", "test_selection.py"]:
            return "integration"
        case [
            "tui",
            "benchmark" | "instances" | "results" | "runtimes" | "test_storage_setup.py",
            *_,
        ]:
            return "tui-services"
        case ["tui", "models" | "profiles", *_]:
            return "tui-resources"
        case ["tui", "jobs" | "manage" | "observations" | "reviews" | "settings" | "shell", *_]:
            return "tui-controls"
        case ["tui", "test_integration.py" | "test_performance.py"]:
            return "tui-controls"
        case [
            "adapters"
            | "benchmarks"
            | "clients"
            | "cli"
            | "contracts"
            | "database"
            | "execution"
            | "instances"
            | "models"
            | "preparation"
            | "profiles"
            | "removal"
            | "runtimes"
            | "telemetry",
            *_,
        ]:
            return "integration"
    raise pytest.UsageError(f"Unclassified test: {item.nodeid}")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--lane", choices=("all", "tui", *LANES), required=True)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    lane = config.getoption("lane")
    wanted = LANES if lane == "all" else TUI if lane == "tui" else (lane,)
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    selected = []
    deselected = []
    for item in items:
        if item.nodeid in seen:
            raise pytest.UsageError(f"Duplicate test: {item.nodeid}")
        seen.add(item.nodeid)
        owner = purpose(item)
        counts[owner] += 1
        if owner in wanted:
            selected.append(item)
        else:
            deselected.append(item)
    if empty := set(LANES) - counts.keys():
        raise pytest.UsageError(f"Empty lanes: {', '.join(sorted(empty))}")
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
