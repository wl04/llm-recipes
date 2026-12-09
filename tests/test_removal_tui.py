import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import removal_tui
from launcher import Recipe, discover_recipes
from local_artifacts import LocalArtifact, RemovalInventory
from removal_execution import RemovalResult
from removal_safety import RemovalPlan, RemovalSpace
from removal_tui import RemovalScreen
from retained_artifacts import Identity, Transfer
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, Input, Static

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = Identity(1, 42, 0o100644, 1_700_000_000_000_000_000, 8)
JOURNAL = "a" * 32


def _recipe() -> Recipe:
    return discover_recipes(ROOT / "recipes")["comfyui"]


def _plan(
    models: Path,
    *,
    user_data: tuple[Path, ...] = (),
    blockers: tuple[str, ...] = (),
) -> RemovalPlan:
    donor = models / "recipes" / "demo" / "models" / "model.gguf"
    inventory = RemovalInventory(
        prefix=Path("/runtime"),
        models=models,
        recipe="demo",
        artifacts=(
            LocalArtifact(donor, "models", 1, 42),
            LocalArtifact(models / "logs" / "demo", "logs", 1, 43),
        ),
        shared=(models / "runtimes" / "strata",),
        blockers=blockers,
        user_data=user_data,
    )
    transfers = (
        Transfer(
            hops=1,
            link=models / "recipes" / "retained" / "models" / "model.gguf",
            source=donor,
            original_target=donor,
            link_identity=PAYLOAD,
            entries=(),
            logical_bytes=8_192,
            share_payloads=True,
        ),
    )
    return RemovalPlan(inventory, transfers, blockers, None, (), RemovalSpace(12_288, 4_096, 8_192))


def _observe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plan: RemovalPlan,
    *,
    journals: tuple[str, ...] = (),
    state: str = "active",
) -> dict[str, Any]:
    """Route the screen's operations through fixtures and record what each call received."""
    calls: dict[str, Any] = {"planned": [], "applied": [], "recovered": []}

    def plan_removal(_prefix: Path, models: Path, recipe: str, **kwargs: Any) -> RemovalPlan:
        calls["planned"].append((recipe, kwargs.get("categories")))
        return plan

    def execute_removal(target: RemovalPlan, **kwargs: Any) -> RemovalResult:
        calls["applied"].append(kwargs)
        kwargs["started"]("b" * 32)
        return RemovalResult(
            "b" * 32, (target.inventory.models / "gone",), (Path("/kept/model.gguf"),)
        )

    def recover_removal(
        prefix: Path, models: Path, operation: str, **_kwargs: Any
    ) -> RemovalResult:
        calls["recovered"].append((prefix, models, operation))
        return RemovalResult(operation, (models / "gone",), ())

    monkeypatch.setattr(removal_tui, "runtime_prefix", lambda: tmp_path / "runtime")
    monkeypatch.setattr(removal_tui, "plan_removal", plan_removal)
    monkeypatch.setattr(
        removal_tui, "trial_registries", lambda *_a, **_k: (Path("/checkout/.git"),)
    )
    monkeypatch.setattr(removal_tui, "removal_operations", lambda *_a, **_k: journals)
    monkeypatch.setattr(removal_tui, "removal_journal_state", lambda *_a, **_k: state)
    monkeypatch.setattr(removal_tui, "execute_removal", execute_removal)
    monkeypatch.setattr(removal_tui, "recover_removal", recover_removal)
    return calls


def _show(recipe: Recipe, models: Path, *, clean: bool = False) -> tuple[App[None], RemovalScreen]:
    """Open the screen and return the same instance the test drives."""
    screen = RemovalScreen(recipe, models, clean=clean)

    class RemovalApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(screen)

    return RemovalApp(), screen


async def _await(condition: Callable[[], bool], message: str) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)
    assert condition(), message


async def _click(pilot: Pilot[None], button: Button) -> None:
    """Click once the button's previous click effect has ended; Textual drops clicks during it."""
    async with asyncio.timeout(5):
        while button.has_class("-active"):
            await pilot.pause(0.05)
    await pilot.click(button)


def _status(screen: RemovalScreen) -> str:
    return str(screen.query_one("#removal-status", Static).content)


def _previewed(screen: RemovalScreen) -> str:
    return str(screen.query_one("#removal-scope", Static).content)


def test_removal_screen_deletes_only_after_preview_and_explicit_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    calls = _observe(monkeypatch, tmp_path, _plan(models))

    async def scenario() -> None:
        app, screen = _show(recipe, models)
        async with app.run_test(size=(110, 40)) as pilot:
            confirm = screen.query_one("#removal-confirm", Button)
            assert confirm.disabled
            assert calls["applied"] == []

            await _click(pilot, screen.query_one("#removal-preview", Button))
            await _await(lambda: screen.plan is not None, "the preview never completed")
            assert calls["applied"] == []
            preview = _previewed(screen)
            assert "delete models: " in preview
            assert "retained shared resource: " in preview
            assert "preserve: " in preview
            assert "8,192 bytes" in preview
            assert "estimated reclaimable 4,096 bytes" in preview
            assert not confirm.disabled

            await _click(pilot, confirm)
            assert calls["applied"] == []
            assert str(confirm.label) == "Confirm"
            assert "Choose Confirm to delete 2 path(s)" in _status(screen)

            await _click(pilot, confirm)
            await _await(lambda: calls["applied"] != [], "the confirmed removal never ran")
            assert calls["applied"][0]["confirm"] is True
            assert calls["applied"][0]["confirm_user_data"] is False
            await _await(lambda: "Deleted 1 path(s)" in _status(screen), "no outcome was reported")
            assert screen.plan is None

    asyncio.run(scenario())


def test_removal_screen_requires_user_data_authorization_before_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    plan = _plan(models, user_data=(models / "comfyui" / "input" / "image.png",))
    calls = _observe(monkeypatch, tmp_path, plan)

    async def scenario() -> None:
        app, screen = _show(recipe, models)
        async with app.run_test(size=(110, 40)) as pilot:
            confirm = screen.query_one("#removal-confirm", Button)
            await _click(pilot, screen.query_one("#removal-preview", Button))
            await _await(lambda: screen.plan is not None, "the preview never completed")
            assert "user data (destructive): " in _previewed(screen)
            authorize = screen.query_one("#removal-user-data", Checkbox)
            assert not authorize.disabled

            await _click(pilot, confirm)
            await _click(pilot, confirm)
            assert calls["applied"] == []
            assert "authorize deleting them first" in _status(screen)

            authorize.value = True
            await pilot.pause()
            await _click(pilot, confirm)
            assert str(confirm.label) == "Confirm"
            await _click(pilot, confirm)
            await _await(lambda: calls["applied"] != [], "the authorized removal never ran")
            assert calls["applied"][0]["confirm_user_data"] is True

    asyncio.run(scenario())


def test_clean_screen_requires_categories_and_blocks_on_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    blockers = ("Unresolved log ownership: /models/logs/demo",)
    calls = _observe(monkeypatch, tmp_path, _plan(models, blockers=blockers))

    async def scenario() -> None:
        app, screen = _show(recipe, models, clean=True)
        async with app.run_test(size=(110, 40)) as pilot:
            preview_button = screen.query_one("#removal-preview", Button)
            await _click(pilot, preview_button)
            assert calls["planned"] == []
            assert "Select at least one category" in _status(screen)

            screen.query_one("#removal-category-logs", Checkbox).value = True
            await pilot.pause()
            await _click(pilot, preview_button)
            await _await(lambda: screen.plan is not None, "the clean preview never completed")
            assert calls["planned"] == [(recipe.name, ("logs",))]
            assert "Blocked: Unresolved log ownership" in _previewed(screen)
            assert screen.query_one("#removal-confirm", Button).disabled
            assert "Clean is blocked" in _status(screen)

    asyncio.run(scenario())


def test_clean_screen_discards_a_preview_when_the_scope_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    calls = _observe(monkeypatch, tmp_path, _plan(models))

    async def scenario() -> None:
        app, screen = _show(recipe, models, clean=True)
        async with app.run_test(size=(110, 40)) as pilot:
            confirm = screen.query_one("#removal-confirm", Button)
            screen.query_one("#removal-category-logs", Checkbox).value = True
            await pilot.pause()
            await _click(pilot, screen.query_one("#removal-preview", Button))
            await _await(lambda: screen.plan is not None, "the clean preview never completed")
            assert not confirm.disabled

            screen.query_one("#removal-root", Input).value = str(tmp_path / "other-root")
            await pilot.pause()
            assert screen.plan is None
            assert confirm.disabled
            assert calls["applied"] == []

    asyncio.run(scenario())


def test_removal_screen_offers_recovery_for_a_pending_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    calls = _observe(monkeypatch, tmp_path, _plan(models), journals=(JOURNAL,))

    async def scenario() -> None:
        app, screen = _show(recipe, models)
        async with app.run_test(size=(110, 40)) as pilot:
            await _click(pilot, screen.query_one("#removal-preview", Button))
            await _await(lambda: screen.plan is not None, "the preview never completed")
            assert f"pending removal journal: {JOURNAL}" in _previewed(screen)
            assert screen.query_one("#removal-confirm", Button).disabled
            recover = screen.query_one("#removal-recover", Button)
            assert not recover.disabled

            await _click(pilot, recover)
            await _await(lambda: calls["recovered"] != [], "recovery was never requested")
            assert calls["recovered"] == [(tmp_path / "runtime", models, JOURNAL)]
            assert f"Reconciled {JOURNAL}" in _status(screen)

    asyncio.run(scenario())


def test_removal_screen_keeps_journal_evidence_after_a_failed_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = _recipe()
    models = tmp_path / "models"
    _observe(monkeypatch, tmp_path, _plan(models))

    def fail(_plan: RemovalPlan, **kwargs: Any) -> RemovalResult:
        kwargs["started"](JOURNAL)
        raise ValueError("Docker authentication failed")

    monkeypatch.setattr(removal_tui, "execute_removal", fail)

    async def scenario() -> None:
        app, screen = _show(recipe, models)
        async with app.run_test(size=(110, 40)) as pilot:
            confirm = screen.query_one("#removal-confirm", Button)
            await _click(pilot, screen.query_one("#removal-preview", Button))
            await _await(lambda: screen.plan is not None, "the preview never completed")
            await _click(pilot, confirm)
            await _click(pilot, confirm)
            await _await(
                lambda: f"Journal {JOURNAL}" in _status(screen), "the failure hid its journal"
            )
            assert "Deleted" not in _status(screen)
            assert "Authenticate and preview again" in _status(screen)
            assert not screen.query_one("#removal-recover", Button).disabled

    asyncio.run(scenario())
