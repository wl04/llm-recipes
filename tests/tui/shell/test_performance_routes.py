import pytest

from llm_recipes.tui.navigation.registry import edges, lookup, validate
from llm_recipes.tui.reviews.view import INTENTS


@pytest.mark.parametrize(
    ("owner", "action", "destination"),
    [
        ("profiles", "shell.benchmark", "benchmark"),
        ("instances", "shell.benchmark", "benchmark"),
        ("instances", "shell.monitor", "monitor"),
        ("instances", "shell.verify", "review"),
        ("benchmark", "benchmark.run", "review"),
        ("benchmark", "benchmark.install", "review"),
        ("job", "job.results", "results"),
        ("jobs", "shell.results", "results"),
        ("results", "results.select", "picker"),
        ("jobs", "shell.manage", "manage"),
        ("manage", "manage.review", "review"),
    ],
)
def test_navigation_returns_to_exact_origin_from_performance_views(
    owner: str, action: str, destination: str
) -> None:
    validate()

    routes = edges()

    assert (owner, action, destination) in routes
    assert (destination, f"{destination}.back", owner) in routes


@pytest.mark.parametrize("operation", ["benchmark", "benchmark.install", "cleanup"])
def test_approval_requires_explicit_confirmation_for_performance_work(operation: str) -> None:
    action, _ = INTENTS[operation]

    assert not lookup(f"review.{action}").binding
