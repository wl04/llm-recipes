import asyncio
from dataclasses import replace

import pytest

from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.navigation.registry import Context, edges, lookup, validate
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.tui.instances.test_managed import settle
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import rendered


@pytest.mark.parametrize("initial", [True, False])
def test_review_refuses_rebuild_when_verify_only_selection_would_change(initial: bool) -> None:
    planner = Planner()
    changed = replace(planner.plan, steps=(Step("build-image", "another"),))
    if initial:
        planner.plan = changed

    def guard(review: Review) -> None:
        if any(step.kind == "build-image" for step in review.steps):
            raise Problem(Reason.CHANGED, "Not the selected image")

    app = LauncherApp(planner, operations=planner)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert app.commands
            app.push_screen(
                ReviewScreen(
                    app.reads,
                    app.commands,
                    Target("store", "p2", "2"),
                    False,
                    lambda: planner.plan,
                    guard=guard,
                    purpose="verify_image",
                )
            )
            await settle(pilot)
            if not initial:
                assert "Verify image" in rendered(app)
                planner.plan = changed
                assert await pilot.click("#review-verify_image")
                await settle(pilot)

            assert "Not the selected image" in rendered(app)
            assert "View changes" not in rendered(app)
            await pilot.press("r")
            await settle(pilot)
            assert "Approval unavailable" in rendered(app)
            await pilot.press("v", "tab", "enter")
            assert len(planner.approvals) == (0 if initial else 1)
            assert not planner.receipt

    asyncio.run(exercise())


@pytest.mark.policy
def test_navigation_limits_workspace_actions_to_matching_resource_context() -> None:
    validate()
    routes = edges()

    assert ("runtimes", "shell.versions", "review") in routes
    assert ("runtimes", "shell.build", "review") in routes
    assert ("profiles", "shell.packaged", "review") in routes
    assert ("profiles", "shell.versions", "review") not in routes
    assert ("editor", "editor.release", "picker") in routes
    assert ("versions", "versions.select", "picker") in routes
    assert ("runtimes", "shell.runtime_advanced", "versions") in routes
    assert ("profiles", "shell.runtime_advanced", "versions") not in routes
    assert ("profiles", "shell.install", "bundle") in routes
    assert ("versions", "versions.verify", "review") in routes
    assert ("job", "job.back", "review") in routes
    assert ("review", "review.back", "versions") in routes
    assert not lookup("versions.verify").availability(Context("versions"))
    assert lookup("versions.verify").availability(Context("versions", actions=("verify",)))
    assert ("models", "shell.variants", "artifacts") in routes
    assert ("artifacts", "artifacts.new", "editor") in routes
    assert ("editor", "editor.import_gguf", "import_gguf") in routes
    assert ("import_gguf", "import_gguf.back", "editor") in routes
    assert ("editor", "editor.install", "bundle") in routes
    assert ("discover", "discover.download", "review") in routes
    assert ("profiles", "shell.new", "editor") in routes
