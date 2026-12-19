import asyncio
from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.domain.contracts import Review, Step
from llm_recipes.tui.app import LauncherApp
from tests.tui.instances.services import SECOND, service
from tests.tui.instances.test_endpoints import BINDING, Endpoints, plan
from tests.tui.instances.test_lifecycle import Live
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import rendered


@pytest.mark.parametrize("shortcut", ["s", "c"])
def test_instance_refuses_same_port_and_model_when_launch_replaced_before_dispatch(
    shortcut: str,
) -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down")
            replacement = service(replace(SECOND, container="c" * 64), 8112)
            services.rows = (replace(replacement, actions=("stop", "connect")),)

            await pilot.press(shortcut)

            assert "unavailable" in rendered(app)
            assert not services.connections
            assert not planner.previews
            assert not planner.approvals

    asyncio.run(run())


def test_stop_disables_approval_when_launch_revision_changes_during_review() -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        planner.plan = Review(
            "store",
            "instances.stop",
            SECOND.key,
            (Step("stop", SECOND.key),),
            facts=(("revision", "launch-1"),),
        )
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "s")
            planner.plan = replace(planner.plan, facts=(("revision", "launch-2"),))

            await pilot.click("#review-stop")
            await app.workers.wait_for_complete()
            await pilot.press("v")

            assert "Approval unavailable" in rendered(app)
            assert not app.screen.query_one("#review-stop").display
            assert len(planner.approvals) == 1

    asyncio.run(run())


@pytest.mark.parametrize("change", ["profile", "service"])
def test_rebind_refuses_replacement_when_picker_observation_changes(change: str) -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        planner.plan = plan("endpoints.rebind")
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e", "b")
            if change == "profile":
                services.profiles = replace(
                    services.profiles, rows=(Row("old", "2", "code", "ready"),)
                )
            else:
                replacement = replace(
                    BINDING,
                    details=tuple(
                        (key, "b" * 64 if key == "service" else value)
                        for key, value in BINDING.details
                    ),
                )
                services.bindings = replace(services.bindings, rows=(replacement,))

            await pilot.press("enter")
            await app.workers.wait_for_complete()

            assert "unavailable" in rendered(app)
            assert not planner.previews
            assert not planner.approvals

    asyncio.run(run())
