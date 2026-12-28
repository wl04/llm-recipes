from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from rich.cells import cell_len

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.components.bar import arrange
from llm_recipes.tui.navigation.registry import (
    ACTIONS,
    VIEWS,
    Action,
    Placement,
    edges,
    lookup,
    validate,
)


def test_edges_reach_every_root_and_return_to_origin_from_details() -> None:
    validate()
    graph = edges()

    assert set(VIEWS) == {destination for _, _, destination in graph}
    for scope in Workspace:
        assert ("profiles", f"shell.{scope}", scope) in graph
        assert (scope, "shell.details", "details") in graph
        assert ("details", "details.back", scope) in graph


def test_edges_returns_only_to_build_origins_when_activating_done() -> None:
    origins = {target for _, action, target in edges() if action == "review.done"}

    assert origins == {"profiles", "runtimes"}


DETAILS = lookup("shell.details")


@pytest.mark.parametrize(
    "invalid",
    [
        replace(DETAILS, id="shell.help"),
        replace(DETAILS, owner="other"),
        replace(DETAILS, binding="ctrl+q"),
        replace(DETAILS, context=""),
        replace(DETAILS, destination="missing"),
        replace(DETAILS, returns=""),
        replace(DETAILS, recovery=""),
        replace(DETAILS, label=""),
    ],
)
def test_validate_refuses_invalid_registry_when_action_changes(invalid: Action) -> None:
    actions = tuple(invalid if item == DETAILS else item for item in ACTIONS)

    with pytest.raises(ValueError, match=r"."):
        validate(actions)


@pytest.mark.parametrize("missing", ["shell.details", "details.back", "shell.jobs"])
def test_validate_refuses_orphaned_view_when_edge_missing(missing: str) -> None:
    with pytest.raises(ValueError, match=r"."):
        validate(tuple(item for item in ACTIONS if item.id != missing))


def test_arrange_blocks_confirmation_and_preserves_back_when_dialog_too_small() -> None:
    back = lookup("quit.back")
    confirm = replace(lookup("quit.confirm"), label="Confirm all pending changes")

    layout = arrange((back, confirm), 20)

    assert layout.visible == (back,)
    assert layout.blocked
    assert not layout.overflow


def test_arrange_keeps_secondary_action_when_only_help_needs_overflow() -> None:
    back, steps, resume, more, help_action = (
        lookup(f"job.{name}") for name in ("back", "steps", "resume_queued", "more", "help")
    )

    layout = arrange((back, steps, resume, more, help_action), 70)

    assert layout.visible == (back, steps, resume, more)
    assert layout.overflow == (help_action,)


def test_arrange_counts_binding_cells_before_placing_a_wide_label() -> None:
    more = lookup("shell.more")
    action = replace(lookup("shell.filter"), binding="ctrl+f", label="Café 界")

    wide = arrange((action, more), 40)
    narrow = arrange((action, more), 24)

    assert wide.visible == (action, more)
    assert narrow.visible == (more,)
    assert narrow.overflow == (action,)


@settings(derandomize=True, database=None, max_examples=50)
@given(
    st.integers(34, 160),
    st.lists(st.sampled_from(["Test", "界界", "Café", "長い名前" * 3]), max_size=8),
)
def test_arrange_preserves_order_and_unique_coverage_for_mixed_width_labels(
    width: int, labels: list[str]
) -> None:
    more = lookup("shell.more")
    secondaries = tuple(
        replace(lookup("shell.filter"), id=f"shell.filter{i}", label=label)
        for i, label in enumerate(labels)
    )
    actions = (DETAILS, *secondaries, more, lookup("shell.quit"), lookup("shell.help"))

    layout = arrange(actions, width)

    assert not layout.blocked
    assert layout.visible[0] == DETAILS
    assert more in layout.visible
    assert sum(cell_len(item.caption) + 4 for item in layout.visible) <= width
    assert sorted(a.id for a in layout.visible + layout.overflow) == sorted(a.id for a in actions)
    assert (
        tuple(a for a in layout.visible + layout.overflow if a.placement == Placement.SECONDARY)
        == secondaries
    )
