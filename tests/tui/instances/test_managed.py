import ast
import asyncio
import json
import shlex
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Static

from llm_recipes import bootstrap
from llm_recipes.application.contracts import InstanceKey, Job, JobState, Workspace
from llm_recipes.application.instances.examples import examples
from llm_recipes.bootstrap import Launcher
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_lifecycle import prepared, start
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered


def interface(backend: Launcher) -> LauncherApp:
    return LauncherApp(
        backend, instances=backend.instances(), operations=backend.operations(spawn=lambda *_: None)
    )


def stops(backend: Launcher) -> list[Job]:
    return [job for job in backend.jobs.recent() if job.review.operation == "instances.stop"]


async def settle(pilot: Pilot[None], *, wait_for_idle: bool = False) -> None:
    async with asyncio.timeout(5):
        await pilot.app.workers.wait_for_complete()
        await pilot.pause(delay=None if wait_for_idle else 0)


async def activate(pilot: Pilot[None], pointer: bool, button: str, *keys: str) -> None:
    if pointer:
        assert await pilot.click(button)
    else:
        await pilot.press(*keys)
    await settle(pilot)


def check_examples(body: Static) -> None:
    assert body.allow_select
    text = str(body.content)
    assert "curl:\n" in text
    assert "python:\n" in text
    curl, python = text.split("curl:\n", 1)[1].split("\n\npython:\n")
    url = "http://127.0.0.1:5190/v1/chat/completions"
    command = shlex.split(curl.replace("\\\n", ""))
    assert command[0] == "curl"
    assert url in command
    payload = json.loads(command[command.index("--data") + 1])
    assert payload["model"] == "local-api"
    assert payload["messages"][0]["role"] == "user"
    ast.parse(python)
    assert url in python
    assert "local-api" in python


def launch_then_edit_profile(tmp_path: Path, run: External) -> tuple[Launcher, InstanceKey, str]:
    backend, profile = prepared(tmp_path, run)
    instance = start(backend, profile)
    backend.profiles().edit(profile.id, 1, replace(profile.draft, served_id="new-id"))
    return backend, instance, profile.id


def check_logs(ui: LauncherApp, profile_id: str) -> None:
    assert ui.screen.id == "logs"
    screen = check_bar(ui)
    assert "loading" in screen
    assert "ready" in screen
    assert "127.0.0.1:5190" in screen
    assert f"Launch: {profile_id} r1" in screen
    assert "Following" in screen


async def check_connection(ui: LauncherApp, pilot: Pilot[None]) -> None:
    assert ui.screen.id == "connect"
    screen = rendered(ui)
    assert "http://127.0.0.1:5190/v1" in screen
    assert "Model ID" in screen
    assert "local-api" in screen
    assert "new-id" not in screen
    assert "curl -q" not in screen
    await pilot.press("e")
    screen = rendered(ui)
    assert "Context: 8192 / Output limit: unknown" in screen
    assert "streaming: configured" in screen
    assert "curl -q" in screen
    check_examples(ui.screen.query_one("#connection-values", Static))
    await pilot.press("end")
    await pilot.pause()
    assert "api.request('POST'" in check_bar(ui)


def check_stop_review(ui: LauncherApp, instance: InstanceKey) -> None:
    assert ui.screen.id == "review"
    assert ui.focused is ui.screen.query_one("#review-back")
    screen = check_bar(ui)
    assert instance.container in screen
    assert instance.endpoint in screen
    assert instance.daemon in screen
    assert "Stop instance" in screen
    assert "No work submitted" in screen


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_instances_preserve_launch_through_logs_connect_and_reviewed_stop_after_profile_edit(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External()
    backend, instance, profile_id = launch_then_edit_profile(tmp_path, run)
    (launch,) = backend.observe(Workspace.INSTANCES).rows
    assert launch.key == instance.key
    ui = interface(backend)
    ui.theme = "textual-light" if pointer else "textual-dark"

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            if pointer:
                await pilot.click(ui.tabs.get_tab("instances"))
            else:
                await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            assert ui.table.selected == launch
            check_bar(ui)

            await activate(pilot, pointer, "#shell-logs", "enter")
            check_logs(ui, profile_id)
            await activate(pilot, pointer, "#logs-pause", "p")
            assert "Paused" in rendered(ui)
            await activate(pilot, pointer, "#logs-follow", "f")
            assert "Following" in rendered(ui)
            await activate(pilot, pointer, "#logs-back", "escape")
            assert ui.table.selected == launch
            assert ui.focused is ui.table or ui.focused is ui.query_one("#shell-logs")
            assert "stop" not in run.effects
            assert run.processes[instance.container].status == "running"

            await activate(pilot, pointer, "#shell-connect", "c")
            await check_connection(ui, pilot)
            await activate(pilot, pointer, "#connect-back", "escape")
            assert ui.table.selected == launch

            await activate(pilot, pointer, "#shell-stop", "s")
            check_stop_review(ui, instance)
            assert not stops(backend)
            await activate(pilot, pointer, "#review-stop", "tab", "enter")
            (job,) = stops(backend)
            assert job.id in rendered(ui)
            assert job.state == JobState.QUEUED
            assert job.review.target == instance.key
            assert dict(job.review.facts)["revision"] == launch.revision
            assert "stop" not in run.effects

            result = backend.run_worker(job.id, job.revision)
            assert result.state == JobState.SUCCEEDED, result.progress
            assert run.effects.count("stop") == 1
            assert run.processes[instance.container].status == "exited"
            await activate(pilot, pointer, "#review-back", "escape")
            assert ui.table.selected is None
            assert ui.table.snapshot is not None
            assert ui.table.snapshot.fresh
            assert not ui.table.snapshot.problem
            assert not ui.table.snapshot.rows
            screen = rendered(ui)
            assert "No instances" in screen
            assert "Select a row" not in screen
            assert ui.focused is ui.query_one("#shell-endpoints")

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", BREAKPOINTS)
def test_instances_show_launch_details_and_safe_stop_review_at_breakpoints(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend, instance, profile_id = launch_then_edit_profile(tmp_path, run)
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            launch = ui.table.selected
            assert launch is not None
            assert launch.key == instance.key
            check_bar(ui)
            await activate(pilot, False, "#shell-logs", "enter")
            check_logs(ui, profile_id)
            await activate(pilot, False, "#logs-back", "escape")
            assert ui.table.selected == launch
            assert ui.focused is ui.table or ui.focused is ui.query_one("#shell-logs")
            await activate(pilot, False, "#shell-connect", "c")
            await check_connection(ui, pilot)
            await activate(pilot, False, "#shell-stop", "escape", "s")
            check_stop_review(ui, instance)
            assert not stops(backend)

    asyncio.run(exercise())
    assert "stop" not in run.effects


def test_logs_refresh_paused_launch_only_on_explicit_request_after_resize(tmp_path: Path) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    instance = start(backend, profile)
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("p")
            assert "Paused" in rendered(ui)
            run.processes[instance.container].status = "exited"
            ui.poll()
            await settle(pilot)
            assert "Ready" in rendered(ui)

            await pilot.resize_terminal(79, 24)
            await pilot.press("f", "r")
            assert ui.screen.id == "guard"
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            screen = rendered(ui)
            assert "Paused" in screen
            assert "Ready" in screen
            await pilot.press("r")
            await settle(pilot)
            screen = rendered(ui)
            assert "Exited" in screen
            assert "Paused" in screen
            assert "stop" not in run.effects

    asyncio.run(exercise())


@pytest.mark.layout
def test_stop_blocks_covered_confirmation_when_terminal_shrinks(tmp_path: Path) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    instance = start(backend, profile)
    ui = interface(backend)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await pilot.press("s")
            await settle(pilot)
            review = ui.screen
            button = review.query_one("#review-stop")
            await pilot.press("tab")
            assert ui.focused is button
            x, y = button.region.center

            for size in ((80, 23), (60, 20)):
                await pilot.resize_terminal(*size)
                await pilot.press("enter", "s")
                await pilot.click(offset=(int(x), min(int(y), size[1] - 1)))
                assert ui.screen.id == "guard"
                assert len(ui.screen_stack) == 3
            await pilot.resize_terminal(80, 24)
            await settle(pilot)

            assert ui.screen is review
            assert instance.container in rendered(ui)
            assert not stops(backend)
            assert "stop" not in run.effects
            assert run.processes[instance.container].status == "running"

    asyncio.run(exercise())


@pytest.mark.integration
def test_examples_omit_commands_when_loopback_url_or_model_id_is_unsafe(tmp_path: Path) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    live = backend.instances().describe_connection(instance)

    for url in (
        "http://example.invalid:5190/v1",
        "http://127.0.0.1:0/v1",
        "http://127.0.0.1:65536/v1",
        "http://127.0.0.1:5190/v1?other",
    ):
        assert examples(replace(live, url=url)) == ()
    for served_id in ("", "name'", "$(id)", "other\nmodel", "x" * 97):
        assert examples(replace(live, served_id=served_id)) == ()


@pytest.mark.parametrize("truncated", [False, True])
def test_logs_hide_multiline_cookie_values_from_cli_and_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, truncated: bool
) -> None:
    class LogSource(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("container", "logs"):
                header = "" if truncated else '{"Cookie": [\n'
                return Result(0, header + '  "session=opaque-example"\n]}\n42 tokens/s\n')
            return super().__call__(argv, foreground=foreground)

    backend, profile = prepared(tmp_path, LogSource())
    instance = start(backend, profile)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    ui = interface(backend)

    async def exercise() -> str:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.INSTANCES)
            await settle(pilot)
            await activate(pilot, False, "#shell-logs", "enter")
            assert ui.screen.id == "logs"
            return rendered(ui)

    lines = call(tmp_path, "logs", instance.key)["lines"]
    display = asyncio.run(exercise())

    for output in ("\n".join(lines), display):
        assert "42 tokens/s" in output
        assert "opaque-example" not in output
        assert "[redacted]" in output
