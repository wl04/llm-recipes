import asyncio
from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Request, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import edges
from tests.tui.instances.services import Services
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until

BINDING = Row(
    "endpoint-key",
    "rev-A",
    "127.0.0.1:8112",
    "reserved",
    "Pi / coding",
    (("port", 8112), ("service", "a" * 64), ("clients", "Pi / coding"), ("leases", 0)),
    ("release", "rebind"),
)


class Endpoints(Services):
    def __init__(self) -> None:
        super().__init__()
        self.rows = ()
        self.bindings = Snapshot(Workspace.INSTANCES, "store", "1", 42, (BINDING,))
        self.profiles = Snapshot(
            Workspace.PROFILES,
            "store",
            "1",
            42,
            (Row("old", "1", "code", "ready"), Row("new", "3", "code", "ready")),
        )

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.INSTANCES and subject == "endpoints":
            return self.bindings
        if scope == Workspace.PROFILES:
            return self.profiles
        return super().observe(scope, subject)


def plan(operation: str) -> Review:
    return Review(
        "store",
        operation,
        BINDING.key,
        (Step("edit", "managed binding"),),
        facts=(("changes", "Update Pi binding"), ("service", "a" * 64), ("port", 8112)),
    )


@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_release_reviews_reserved_service_and_returns_from_job_when_no_instances(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        planner.plan = plan("endpoints.release")
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            assert "No instances" in check_bar(app)
            await pilot.click("#shell-endpoints")
            await app.workers.wait_for_complete()
            await pilot.pause()

            screen = check_bar(app)
            assert "Active and reserved ports" in screen
            assert "Reservations survive Stop" in screen
            assert "Pi / coding" in screen
            assert "a" * 64 in screen
            await pilot.click("#endpoints-release")
            assert app.focused is app.screen.query_one("#review-back")
            assert "Update Pi binding" in check_bar(app)
            assert planner.previews == [
                (
                    Request("endpoints.release", BINDING.key, (("revision", "rev-A"),)),
                    services.bindings,
                )
            ]
            assert not planner.approvals
            await pilot.click("#review-release")
            await app.workers.wait_for_complete()
            await pilot.press("j")
            assert app.screen.id == "job"
            await pilot.press("escape", "escape")
            assert app.screen.id == "endpoints"
            await pilot.click("#endpoints-back")
            assert len(app.screen_stack) == 1
            assert len(planner.approvals) == 1
            assert ("job", "job.back", "review") in edges()
            assert ("review", "review.back", "endpoints") in edges()

    asyncio.run(run())


def test_refresh_ignores_detached_endpoint_action_when_instances_are_empty() -> None:
    async def run() -> None:
        services = Endpoints()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=(160, 45)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            action = app.query_one("#shell-endpoints")
            assert app.focused is action
            await action.remove()
            app.set_focus(None)
            previous = app.table.snapshot

            app.refresh_inventory(background=True)
            await wait_until(
                pilot,
                lambda: app.table.snapshot is not None and app.table.snapshot is not previous,
                "refreshed Instances inventory",
            )

            assert "No instances" in rendered(app)
            assert app.focused is not action

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_rebind_reviews_only_chosen_revision_when_profile_labels_collide(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        planner.plan = plan("endpoints.rebind")
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e", "b")
            assert app.screen.id == "picker"
            await pilot.press("escape")
            assert not planner.previews
            await pilot.click("#endpoints-rebind")
            await pilot.press("down", "enter")

            assert planner.previews == [
                (
                    Request(
                        "endpoints.rebind",
                        BINDING.key,
                        (("revision", "rev-A"), ("profile", "new"), ("profile_revision", "3")),
                    ),
                    services.bindings,
                )
            ]
            assert "new" in rendered(app)
            assert not planner.approvals
            await pilot.resize_terminal(80, 23)
            await pilot.press("enter", "b")
            await pilot.resize_terminal(*size)
            await app.workers.wait_for_complete()
            assert not planner.approvals
            await pilot.click("#review-rebind")
            await app.workers.wait_for_complete()
            assert len(planner.approvals) == 1
            assert ("endpoints", "endpoints.rebind", "picker") in edges()
            assert ("review", "review.back", "endpoints") in edges()

    asyncio.run(run())


def test_reconcile_excludes_reassignment_when_client_edit_interrupted() -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        row = replace(BINDING, state="uncertain", actions=("reconcile",))
        services.bindings = replace(services.bindings, rows=(row,))
        planner.plan = plan("endpoints.reconcile")
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e", "b", "l")
            assert app.screen.id == "endpoints"
            assert not planner.previews
            await pilot.press("e")
            assert planner.previews[-1][0] == Request(
                "endpoints.reconcile", BINDING.key, (("revision", "rev-A"),)
            )
            await pilot.click("#review-reconcile")
            await app.workers.wait_for_complete()
            assert len(planner.approvals) == 1

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["stale", "store", "leases", "missing", "denied"])
def test_rebind_refuses_unsafe_selection_when_authority_or_service_unavailable(
    failure: str,
) -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        services.failure = Problem(Reason.DENIED, "Docker unavailable")
        if failure == "stale":
            services.bindings = replace(services.bindings, fresh=False)
        elif failure == "store":
            services.profiles = replace(services.profiles, store="other")
        elif failure == "leases":
            row = replace(BINDING, details=(*BINDING.details[:-1], ("leases", 1)), actions=())
            services.bindings = replace(services.bindings, rows=(row,))
        elif failure == "missing":
            services.profiles = replace(services.profiles, rows=())
        else:
            services.bindings = replace(services.bindings, problem=Reason.DENIED)
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e", "b", "enter")

            assert app.screen.id != "review"
            assert not planner.previews
            assert not planner.approvals
            if failure == "leases":
                assert "verification" in rendered(app)

    asyncio.run(run())
