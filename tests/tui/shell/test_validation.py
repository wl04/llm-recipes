from dataclasses import replace

import pytest

from llm_recipes.tui.navigation.registry import ACTIONS, Action, Placement, lookup, validate


@pytest.mark.parametrize("identifier", ["shell.profiles", "guard.quit", "quit.confirm"])
def test_validate_rejects_missing_routes_when_initial_or_guard_view_is_reachable(
    identifier: str,
) -> None:
    actions = tuple(item for item in ACTIONS if item.id != identifier)

    with pytest.raises(ValueError, match=r"."):
        validate(actions)


@pytest.mark.parametrize(
    "invalid",
    [
        replace(lookup("shell.filter"), binding="?"),
        replace(lookup("filter.back"), binding=""),
        replace(lookup("shell.models"), id="shell."),
        replace(lookup("shell.details"), placement=Placement.BACK),
        replace(lookup("shell.refresh"), command="exit"),
        replace(lookup("quit.confirm"), returns=""),
    ],
)
def test_validate_rejects_invalid_ownership_or_alias_collisions_for_shell_actions(
    invalid: Action,
) -> None:
    actions = tuple(invalid if item.id == invalid.id else item for item in ACTIONS)
    if invalid.id == "shell.":
        actions = (*actions, invalid)

    with pytest.raises(ValueError, match=r"."):
        validate(actions)
