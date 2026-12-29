"""Navigate mounted launcher controls through Pilot input."""

from textual.pilot import Pilot
from textual.widget import Widget
from textual.widgets import Button, OptionList, Tabs

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.runtimes.build import RuntimeBuild
from tests.tui.waits import wait_until


async def focus_control(pilot: Pilot[None], control: Widget, *, key: str | None = None) -> None:
    """Use the shorter keyboard route unless the caller specifies a direction."""
    screen = control.screen
    start = screen.focused
    if start is control:
        return
    chain = screen.focus_chain
    if key is None:
        key = "tab"
        if start is not None and start in chain and control in chain:
            forward = (chain.index(control) - chain.index(start)) % len(chain)
            if forward > len(chain) - forward:
                key = "shift+tab"
    for _ in range(len(chain)):
        await pilot.press(key)
        if screen.focused is control:
            return
        if screen.focused is start:
            break
    assert screen.focused is control, f"Could not reach {control} with {key}"


async def select_workspace(pilot: Pilot[None], app: LauncherApp, workspace: Workspace) -> None:
    """Select a tab by keyboard and continue in its inventory."""
    assert len(app.screen_stack) == 1 or isinstance(app.screen, RuntimeBuild)
    if app.first_read:
        # The first completed read claims focus for the inventory.
        await wait_until(pilot, lambda: not app.first_read, "initial inventory focus")
    switching = app.tabs.active != workspace
    if switching:
        if not isinstance(app.screen, RuntimeBuild):
            await focus_control(pilot, app.tabs.query_one(Tabs), key="shift+tab")
        workspaces = tuple(Workspace)
        offset = workspaces.index(workspace) - workspaces.index(Workspace(app.tabs.active))
        right = offset % len(workspaces)
        left = len(workspaces) - right
        keys = ["right"] * right if right <= left else ["left"] * left
        await pilot.press(*keys)
        assert app.tabs.active == workspace
    await wait_until(pilot, lambda: not app.table.loading, f"{workspace} inventory")
    landing: Widget = app.table
    if workspace == Workspace.RUNTIMES and app.runtimes and app.commands:
        await wait_until(pilot, lambda: isinstance(app.screen, RuntimeBuild), "runtime workspace")
        landing = app.screen.query_one("#build-releases")
    elif workspace == Workspace.PROFILES and app.first_use.display:
        landing = app.first_use
    elif workspace == Workspace.INSTANCES and not app.table.display:
        landing = app.bar.query_one("#shell-endpoints", Button)
    if switching:
        await wait_until(pilot, lambda: app.focused is landing, f"{workspace} entry focus")
    else:
        await focus_control(pilot, landing)


async def press_button(pilot: Pilot[None], button: Button) -> None:
    assert button.display
    assert not button.disabled
    await focus_control(pilot, button)
    if button.has_class("-active"):
        # Textual ignores Enter while the previous press is still highlighted.
        await wait_until(pilot, lambda: not button.has_class("-active"), f"{button.id} to release")
    await pilot.press("enter")


async def activate_action(pilot: Pilot[None], app: LauncherApp, action: str) -> None:
    """Press a named action on its bar or in its More menu."""
    button = app.screen.query_one(f"#{action.replace('.', '-')}", Button)
    if button.display:
        await press_button(pilot, button)
        return

    owner = action.partition(".")[0]
    await press_button(pilot, app.screen.query_one(f"#{owner}-more", Button))
    menu = app.screen.query_one(OptionList)
    index = menu.get_option_index(action)
    await pilot.press("home", *(["down"] * index), "enter")
