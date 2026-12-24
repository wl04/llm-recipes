import asyncio
from dataclasses import replace

import pytest
from textual.widgets import Static

from llm_recipes.application.contracts import Connection, InstanceKey, Request, Workspace
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import edges
from tests.tui.instances.services import FIRST, SECOND, Services, service
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered

SIZES = [*PRINCIPAL, *BREAKPOINTS]


class Live(Services):
    def __init__(self) -> None:
        super().__init__()
        self.rows = tuple(
            replace(row, state="ready", actions=("logs", "connect", "stop", "pi"))
            for row in self.rows
        )
        self.connections: list[InstanceKey] = []
        self.descriptor = Connection(
            SECOND,
            "http://127.0.0.1:8112/v1",
            "model-id",
            8192,
            1024,
            (
                ("streaming", "verified"),
                ("images", "unknown"),
                ("tools", "configured"),
                ("reasoning", "advertised"),
                ("curl", "curl http://127.0.0.1:8112/v1/models"),
                ("python", "# Python\nprint('[red]model-id')"),
            ),
        )
        self.error: Problem | None = None

    def describe_connection(self, instance: InstanceKey) -> Connection:
        self.connections.append(instance)
        if self.error:
            raise self.error
        return self.descriptor


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES)
def test_instances_show_launch_revision_and_elapsed_without_readiness_while_loading(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services = Services()
        app = LauncherApp(services, instances=services, operations=Planner())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)

            screen = rendered(app)
            assert "Launch: coding r7" in screen
            assert "22s" in screen
            assert "loading" in screen
            assert "ready" not in screen
            assert not app.check_action("invoke", ("shell.connect",))
            check_bar(app)
            await pilot.press("i")
            assert "Settings at launch" in rendered(app)
            await pilot.press("i")
            assert "Launch identity" in rendered(app)
            assert FIRST.container in rendered(app)
            await pilot.press("escape", "enter")
            assert app.screen.id == "logs"
            check_bar(app)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_stop_reviews_exact_launch_and_recovers_receipt_when_response_lost(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        planner.lose = True
        planner.plan = Review(
            "store",
            "instances.stop",
            SECOND.key,
            (Step("stop", SECOND.key),),
            facts=(("revision", "launch-1"), ("port", 8112), ("changes", "End service")),
        )
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "s")
            assert app.screen.id == "review"
            assert app.focused is app.screen.query_one("#review-back")
            assert SECOND.container in rendered(app)
            assert "End service" in rendered(app)
            assert "reserved" in rendered(app)
            check_bar(app)
            await pilot.press("enter")
            assert not planner.approvals
            await pilot.click("#shell-stop")
            assert planner.previews[-1] == (
                Request("instances.stop", SECOND.key, (("revision", "launch-1"),)),
                app.table.snapshot,
            )
            await pilot.click("#review-stop")
            await app.workers.wait_for_complete()
            assert "Submission unknown" in rendered(app)
            await pilot.press("escape", "s", "k")
            await app.workers.wait_for_complete()

            assert len(planner.approvals) == 1
            assert planner.checks == [planner.approvals[0][1]]
            assert "exact-job" in rendered(app)
            await pilot.press("j", "escape", "escape")
            assert app.table.selected == services.rows[1]
            assert len(app.screen_stack) == 1

    asyncio.run(run())


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES)
def test_connect_presents_selectable_examples_and_evidence_for_exact_launch(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down")
            await pilot.click("#shell-connect")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "connect"
            assert services.connections == [SECOND]
            screen = rendered(app)
            assert "OpenAI-compatible connection" in screen
            assert "Base URL" in screen
            assert "http://127.0.0.1:8112/v1" in screen
            assert "Model ID" in screen
            assert "model-id" in screen
            assert "Use the host port, not the container port." in screen
            assert "Read only. No client configuration has changed." in screen
            assert "curl http" not in screen
            assert app.focused is app.screen.query_one("#connect-back")
            await pilot.click("#connect-examples")
            screen = check_bar(app)
            for value in ("8192", "1024", "verified", "configured", "curl http"):
                assert value in screen
            body = app.screen.query_one("#connection-values", Static)
            assert body.allow_select
            assert "curl http" in str(body.content)
            assert "# Python\nprint('[red]model-id')" in str(body.content)
            await pilot.press("e")
            assert "curl http" not in rendered(app)
            assert "http://127.0.0.1:8112/v1" in rendered(app)
            await pilot.click("#connect-back")
            assert app.table.selected == services.rows[1]
            assert not planner.previews
            assert not planner.approvals

    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["replacement", "model", "identity", "port", "inaccessible", "url"]
)
def test_connect_withholds_examples_and_pi_when_descriptor_changes(change: str) -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "c")
            await pilot.press("e")
            assert "Review Pi setup" in rendered(app)
            assert "curl http" in rendered(app)
            if change == "replacement":
                services.rows = (service(FIRST, 8112),)
            elif change == "model":
                services.descriptor = replace(services.descriptor, served_id="wrong")
            elif change == "identity":
                services.descriptor = replace(services.descriptor, instance=FIRST)
            elif change == "port":
                original = services.rows[1]
                facts = dict(original.details)
                facts["port"] = 8113
                services.rows = (
                    services.rows[0],
                    replace(original, revision="launch-2", details=tuple(facts.items())),
                )
                services.descriptor = replace(services.descriptor, url="http://127.0.0.1:8113/v1")
            elif change == "url":
                services.descriptor = replace(services.descriptor, url="http://example.invalid")
            else:
                services.error = Problem(Reason.UNAVAILABLE, "Service unavailable")

            app.poll()
            await app.workers.wait_for_complete()
            await pilot.press("p")

            assert "unavailable" in rendered(app)
            assert "curl http" not in rendered(app)
            assert "8112/v1" not in rendered(app)
            assert "8113/v1" not in rendered(app)
            assert "Review Pi setup" not in rendered(app)
            assert "Examples" not in rendered(app)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1
            if change == "replacement":
                assert app.table.selected is None
            assert not planner.previews
            assert not planner.approvals

    asyncio.run(run())


def test_pi_requires_new_decision_when_client_file_changes() -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        planner.plan = Review(
            "store",
            "clients.pi",
            SECOND.key,
            (Step("configure", "client"),),
            facts=(("changes", "Add binding"), ("before", "first-hash")),
        )
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "c")
            await pilot.click("#connect-pi")
            assert "Add binding" in rendered(app)
            assert planner.previews[-1][0] == Request(
                "clients.pi", SECOND.key, (("revision", "launch-1"),)
            )
            planner.plan = replace(planner.plan, facts=(("before", "changed-hash"),))
            await pilot.click("#review-pi")
            await app.workers.wait_for_complete()

            assert "Review changed" in rendered(app)
            assert not app.screen.query_one("#review-pi").display
            await pilot.press("v")
            assert "changed-hash" in rendered(app)
            await pilot.press("escape")
            assert app.screen.id == "connect"
            assert len(planner.approvals) == 1
            assert ("review", "review.back", "connect") in edges()

    asyncio.run(run())


def test_connect_offers_discovery_without_writes_when_pi_not_available() -> None:
    async def run() -> None:
        services, planner = Live(), Planner()
        services.rows = (replace(services.rows[1], actions=("connect",)),)
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("c", "p")

            assert "discovery" in rendered(app)
            assert "Review Pi setup" not in rendered(app)
            assert not planner.previews
            assert not planner.approvals

    asyncio.run(run())
