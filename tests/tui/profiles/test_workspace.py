"""Profiles decisions and effects on the mounted workspace."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Observations, Row, Snapshot, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.tui.workspaces.instances.identity import Launch
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, ready, start
from tests.instances.test_prepare import selected
from tests.instances.test_verification import API
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor_frames import mounted_editor
from tests.tui.reviews.visual_report import MODES
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_until


@pytest.mark.layout
@pytest.mark.parametrize("size", [(80, 24), (120, 30), (160, 45), (216, 56)])
@pytest.mark.parametrize("mode", MODES)
def test_profiles_keep_selection_and_show_each_decision_until_explicit_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    backend = replace(backend, verifier=Verifier(api))
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with asyncio.timeout(30), app.run_test(size=size) as pilot:
            await settle(pilot)
            for action, operation, selector in (
                ("Prepare", "prepare", "#shell-prepare"),
                ("Start", "instances.start", "#shell-start"),
                ("Connect", "", "#shell-profile_connect"),
            ):

                def offered(label: str = action) -> bool:
                    return f"Enter {label}" in rendered(app)

                await wait_until(pilot, offered, action)
                assert app.table.has_focus
                assert app.table.selected
                assert app.table.selected.key == profile.id
                assert len(app.screen_stack) == 1
                assert f"Enter {action}" in check_bar(app)
                text = rendered(app)
                assert profile.draft.name in text
                assert "Device" in text
                assert "sha256:" not in text
                if action == "Start":
                    assert "Prepared" in text
                assert ("http://127.0.0.1:5190/v1" in text) == (action == "Connect")
                (tmp_path / f"{action}.svg").write_text(app.export_screenshot())
                assert not any(j.review.operation == operation for j in backend.jobs.recent())
                if mode == "light":
                    assert await pilot.click(selector)
                else:
                    await pilot.press("enter")
                if not operation:
                    break

                def admitted(name: str = operation) -> bool:
                    return any(j.review.operation == name for j in backend.jobs.recent())

                await wait_until(pilot, admitted, operation)
                await settle(pilot)
                (job,) = [j for j in backend.jobs.recent() if j.review.operation == operation]
                assert job.state == JobState.QUEUED
                assert app.tabs.active == Workspace.PROFILES
                await wait_until(pilot, lambda: rendered(app).count("Queued") >= 2, "inline queue")
                assert "Back leaves" not in rendered(app)
                assert "Prepared / recheck" not in rendered(app)
                assert "Device" in rendered(app)
                assert job.id not in rendered(app)
                (tmp_path / f"{action}-queued.svg").write_text(app.export_screenshot())
                assert backend.run_worker(job.id, job.revision).state == JobState.SUCCEEDED
                app.poll()
            await wait_until(
                pilot,
                lambda: app.screen.id == "connect" and "http://127.0.0.1:5190/v1" in rendered(app),
                "verified Connect endpoint",
            )
            await pilot.press("escape")
            await settle(pilot)
            assert app.table.selected
            assert app.table.selected.key == profile.id

    asyncio.run(exercise())


@pytest.mark.parametrize("field", ["profile_revision", "served_id", "service", "port"])
def test_connect_refuses_changed_binding_after_ready_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)
    app = mounted_editor(backend, monkeypatch, "dark")
    inspect = Launch.inspect

    def changed(
        launch: Launch, observations: Observations, action: str | None = None
    ) -> tuple[Snapshot, Row]:
        snapshot, row = inspect(launch, observations, action)
        if action == "connect":
            facts = dict(row.details)
            facts[field] = 9999 if field in ("port", "profile_revision") else "other"
            row = replace(row, details=tuple(facts.items()))
        return snapshot, row

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "ready launch")
            monkeypatch.setattr(Launch, "inspect", changed)

            await pilot.press("enter")
            await settle(pilot)

            assert len(app.screen_stack) == 1
            assert "Service changed" in rendered(app)

    asyncio.run(exercise())
