import asyncio
from dataclasses import replace

import pytest

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import InstanceKey, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Reason
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.results import Monitor
from tests.contracts.test_interfaces import Inventory
from tests.tui.instances.test_managed import activate, settle
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered

INSTANCE = InstanceKey("endpoint", "engine", "a" * 64)
ROW = Row(
    INSTANCE.key,
    "1",
    "demo",
    "running",
    details=(("endpoint", "endpoint"), ("daemon", "engine"), ("container", "a" * 64)),
)
ORIGIN = Snapshot(Workspace.INSTANCES, "store", "1", 20, (ROW,))
READING = Row(
    ROW.key,
    "1234",
    "Host-wide resources",
    "Incomplete",
    details=(
        ("device", "pci:demo"),
        ("gpu_busy_percent", 0),
        ("memory_available_bytes", 512),
        ("cpu_busy_ticks", None),
        ("unavailable", "CPU denied"),
    ),
)


class Samples(Inventory):
    def __init__(self) -> None:
        self.calls: list[tuple[Workspace, str]] = []
        self.sample = replace(ORIGIN, rows=(READING,))

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        self.calls.append((scope, subject))
        return self.sample


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_monitor_observes_only_visible_host_samples_for_the_exact_instance(
    size: tuple[int, int],
    pointer: bool,
    reports: Reports,
) -> None:
    samples = Samples()
    service = Performance("store", (), samples, reports)
    app = LauncherApp(Inventory())

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            origin, focus = app.screen, app.focused
            await app.push_screen(Monitor(app.reads, service, ORIGIN, ROW))
            await settle(pilot)

            text = rendered(app)
            assert "Host-wide" in text
            assert "not per-process" in text
            assert "GPU busy: 0%" in text
            assert "CPU busy: unavailable" in text
            assert "512 bytes" in text
            assert "CPU denied" in text
            assert samples.calls == [(Workspace.INSTANCES, "monitor:" + ROW.key)]
            check_bar(app)
            app.poll()
            await settle(pilot)
            assert len(samples.calls) == 2
            await activate(pilot, pointer, "#monitor-help", "ctrl+p")
            assert app.screen.id == "help"
            app.poll()
            await pilot.press("r")
            await settle(pilot)
            assert len(samples.calls) == 2
            await pilot.press("escape")
            await settle(pilot)
            assert len(samples.calls) == 3
            await activate(pilot, pointer, "#monitor-back", "escape")
            app.poll()
            assert app.screen is origin
            assert app.focused is focus
            assert samples.calls == [(Workspace.INSTANCES, "monitor:" + ROW.key)] * 3

    asyncio.run(exercise())


@pytest.mark.parametrize("fault", ["store", "key", "stale", "changed"])
def test_monitor_stops_polling_and_clears_old_measurements_after_identity_loss(
    fault: str,
    reports: Reports,
) -> None:
    samples = Samples()
    app = LauncherApp(Inventory())
    service = Performance("store", (), samples, reports)
    invalid = {
        "store": replace(samples.sample, store="other"),
        "key": replace(samples.sample, rows=(replace(READING, key="other"),)),
        "stale": replace(samples.sample, fresh=False),
        "changed": replace(samples.sample, problem=Reason.CHANGED, blockers=("Stopped",)),
    }

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await app.push_screen(Monitor(app.reads, service, ORIGIN, ROW))
            await settle(pilot)
            assert "GPU busy" in rendered(app)
            samples.sample = invalid[fault]
            await pilot.press("r")
            await settle(pilot)
            app.poll()
            await settle(pilot)

            assert len(samples.calls) == 2
            assert "GPU busy" not in rendered(app)
            assert "changed" in rendered(app).lower()

    asyncio.run(exercise())


def test_monitor_rejects_wrong_origin_before_sampling(reports: Reports) -> None:
    samples = Samples()
    app = LauncherApp(Inventory())
    service = Performance("other", (), samples, reports)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await app.push_screen(Monitor(app.reads, service, ORIGIN, ROW))
            await settle(pilot)

            assert not samples.calls
            assert "changed" in rendered(app).lower()

    asyncio.run(exercise())
