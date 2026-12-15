import asyncio
import os
from dataclasses import replace
from pathlib import Path
from tempfile import gettempdir
from threading import Event

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from llm_recipes.application.benchmarking import Evidence, Metric
from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.catalog import Resource
from llm_recipes.domain.contracts import canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.workspaces.results import Results
from tests.benchmarks.reports.test_reports import IDENTITY, INTENT, KEY, PLAN, RAW, private
from tests.contracts.test_interfaces import Inventory
from tests.tui.instances.test_lifecycle import SIZES
from tests.tui.instances.test_managed import activate, settle
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered


@pytest.fixture
def performance(catalog: Catalog, reports: Reports) -> Performance:
    directory = reports.create(INTENT)
    private(directory / "results.json")
    assert reports.native(INTENT) == RAW
    evidence = Evidence(
        "partial",
        7,
        "demo",
        ("lookup",),
        (Metric("delay", 0, "µs", 3, "provider estimate"),),
        1,
        ("Insufficient samples",),
    )
    reports.publish(INTENT, PLAN, evidence, (*IDENTITY, ("scope", "borrowed")), (), 0)
    return Performance(catalog.identity, (), Inventory(), reports)


def receipt(service: Performance) -> Target:
    return Target(service.store, KEY, service.reports.show(KEY).fingerprint)


async def capture(app: LauncherApp, pilot: Pilot[None]) -> None:
    if not (output := os.getenv("LLM_RECIPES_RESULTS_SVG")):
        return
    directory = Path(output).resolve(strict=True)
    assert directory.is_relative_to(Path(gettempdir()).resolve())
    assert not directory.is_relative_to(Path(__file__).resolve().parents[3])
    assert directory.stat().st_mode & 0o077 == 0
    original = app.size
    for width, height in SIZES:
        await pilot.resize_terminal(width, height)
        await settle(pilot)
        check_bar(app)
        svg = app.export_screenshot(title="Benchmark results")
        with (directory / f"result-{width}x{height}.svg").open("x", encoding="utf-8") as file:
            file.write(svg)
    await pilot.resize_terminal(*original)
    await settle(pilot)


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_results_export_verified_native_evidence_after_explicit_selection(
    performance: Performance,
    tmp_path: Path,
    size: tuple[int, int],
    pointer: bool,
) -> None:
    app = LauncherApp(Inventory())
    app.theme = "textual-light" if pointer else "textual-dark"
    destination = tmp_path / "private"

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            origin, focus = app.screen, app.focused
            screen = Results(app.reads, performance, False)
            await app.push_screen(screen)
            await settle(pilot)
            assert "Choose report" in rendered(app)
            assert "delay" not in rendered(app)
            await activate(pilot, pointer, "#results-select", "f2")
            assert app.screen.id == "picker"
            assert isinstance(app.focused, OptionList)
            assert "fixture small" in rendered(app)
            await activate(pilot, pointer, "#picker-choose", "enter")

            text = rendered(app)
            for detail in (
                "fixture 1",
                "small",
                "partial",
                "delay: 0 µs",
                "provider estimate",
                "3 samples",
                "Failures: 1",
                "Insufficient samples",
                "Completed: lookup",
                "sensitive",
            ):
                assert detail in text
            assert "native only" not in text
            assert "borrowed" in str(screen.body.content)
            assert "html" not in str(screen.body.content).lower()
            if size == (120, 30) and not pointer:
                await capture(app, pilot)
            field = screen.query_one(Input)
            assert await pilot.click(field)
            await pilot.press("r", "question_mark", "enter", "ctrl+s")
            assert field.value == "r?"
            assert app.screen is screen
            field.value = str(destination)
            await pilot.pause()
            await pilot.resize_terminal(79, 24)
            await pilot.press("ctrl+s", "f2")
            assert app.screen.id == "guard"
            assert not destination.exists()
            await pilot.resize_terminal(*size)
            await settle(pilot)
            assert field.value == str(destination)
            assert not destination.exists()
            check_bar(app)
            await activate(pilot, pointer, "#results-export", "ctrl+s")
            await pilot.press("ctrl+s")
            await settle(pilot)

            assert (destination / "results.json").read_bytes() == RAW
            assert "Exported" in rendered(app)
            assert "native only" not in rendered(app)
            await activate(pilot, pointer, "#results-back", "escape")
            assert app.screen is origin
            assert app.focused is focus

    asyncio.run(exercise())


@pytest.mark.parametrize("stale_at", ["refresh", "export", "entry"])
def test_results_refuse_replacement_without_substituting_another_job_receipt(
    performance: Performance,
    tmp_path: Path,
    stale_at: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = LauncherApp(Inventory())
    target = receipt(performance)
    changed = replace(performance.reports.show(KEY), label="replacement")
    destination = tmp_path / "out"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            selected = replace(target, store="other") if stale_at == "entry" else target
            screen = Results(app.reads, performance, False, target=selected)
            await app.push_screen(screen)
            await settle(pilot)
            if stale_at != "entry":
                assert "delay" in rendered(app)
                screen.query_one(Input).value = str(destination)
                await pilot.pause()
                monkeypatch.setattr(performance.reports, "show", lambda key: changed)
                if stale_at == "refresh":
                    await pilot.press("r")
                    await settle(pilot)
            await pilot.press("ctrl+s", "f2")
            await settle(pilot)

            assert app.screen is screen
            assert "changed" in rendered(app).lower()
            assert "delay" not in rendered(app)
            assert "replacement" not in rendered(app)
            assert not destination.exists()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"schema": 2, "result": {"metrics": ["invented"]}}, "Unrecognized"),
        ({"schema": 1, "result": {"outcome": "unsupported", "schema": 98}}, "Unrecognized"),
        ({"schema": 1, "result": {"outcome": "failed"}}, "failed"),
    ],
)
def test_results_distinguish_unavailable_measurements_from_zero(
    performance: Performance,
    payload: dict[str, object],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = LauncherApp(Inventory())
    report = replace(performance.reports.show(KEY), payload=canonical(payload))
    monkeypatch.setattr(performance.reports, "show", lambda key: report)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = Results(app.reads, performance, True, target=receipt(performance))
            await app.push_screen(screen)
            await settle(pilot)

            text = rendered(app)
            assert message in text
            assert "Metrics unavailable" in text
            assert "invented" not in text
            assert "Failures: 0" not in text

    asyncio.run(exercise())


def test_results_block_export_when_typing_during_report_selection(
    performance: Performance,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = LauncherApp(Inventory())
    destination = tmp_path / "out"
    started, release = Event(), Event()
    original = performance.reports.list

    def delayed() -> tuple[Resource, ...]:
        started.set()
        assert release.wait(5)
        return original()

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = Results(app.reads, performance, False)
            await app.push_screen(screen)
            await settle(pilot)
            await activate(pilot, False, "", "f2")
            await activate(pilot, False, "", "enter")
            monkeypatch.setattr(performance.reports, "list", delayed)
            await pilot.press("f2")
            try:
                assert await asyncio.to_thread(started.wait, 5)
                screen.query_one(Input).value = str(destination)
                await pilot.pause()
                await pilot.press("ctrl+s")
            finally:
                release.set()
            await settle(pilot)

            assert not destination.exists()
            assert app.screen.id == "picker"

    asyncio.run(exercise())
