"""Render the real shell with fixed examples. Run with python -m scripts.generate_screenshots."""

import argparse
import asyncio
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from textual.app import App

from llm_recipes.application import removal
from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import (
    JobState,
    Progress,
    Request,
    Row,
    Snapshot,
    StorageLocation,
    Workspace,
)
from llm_recipes.application.profiles.workspace import Welcome
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Reason, Review, Step, canonical
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.storage import StorageApp
from llm_recipes.tui.workspaces.jobs import detail
from llm_recipes.tui.workspaces.manage import LABELS
from llm_recipes.tui.workspaces.results import Results
from tests.instances.external import DEVICE, External, Hardware
from tests.tui.instances.services import FIRST, Services, service
from tests.tui.instances.test_managed import settle
from tests.tui.jobs.test_detail import Jobs
from tests.tui.shell.test_shell import check_bar

DEFAULT = Path(__file__).resolve().parents[1] / "docs/ui/screens"
STEPS = (
    Step("pull-base", "ROCm base", size=34_359_738_368, access=("docker", "network")),
    Step("build-image", "Strata v0.2.28", requires=("pull-base",), access=("docker",)),
    Step(
        "convert",
        "Writer / BF16",
        inputs=(("role", "pack"),),
        requires=("build-image",),
        access=("docker", "cpu"),
    ),
)


class Examples(Jobs):
    profiles: tuple[Row, ...] = ()

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.PROFILES:
            return replace(self.current, scope=scope, rows=self.profiles)
        if scope == Workspace.INSTANCES:
            return replace(
                self.current,
                scope=scope,
                fresh=False,
                problem=Reason.INTERACTIVE,
                blockers=("Docker access requires foreground authentication.",),
            )
        return super().observe(scope, subject)

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        assert request == Request("prepare", "writer")
        return Review(
            snapshot.store,
            request.operation,
            request.target,
            STEPS,
            facts=(
                ("identity", canonical({"revision": 2})),
                ("compatibility", "preparation_required"),
                ("transfer_bytes", 34_359_738_368),
                ("peak_disk", 103_079_215_104),
                ("estimate", canonical({"fit": "unknown"})),
            ),
            warnings=("Disk estimates include build scratch. GPU fit has not been measured.",),
        )


class SampleReports:
    report = Resource(
        "report:" + "a" * 32,
        Kind.REPORT,
        "Sample latency",
        canonical(
            {
                "schema": 1,
                "provider": "Example",
                "version": "1",
                "preset": "short",
                "identity": {"model": "writer", "scope": "borrowed", "context": 8192},
                "requested": ["decode", "prefill"],
                "artifacts": ["results.json", "benchmark.json"],
                "result": {
                    "outcome": "partial",
                    "completed": ["decode"],
                    "schema": 2,
                    "corpus": "sample",
                    "failures": 1,
                    "warnings": ["Incomplete prefill samples"],
                    "metrics": [
                        {
                            "name": "Latency",
                            "value": 12,
                            "unit": "ms",
                            "samples": 3,
                            "source": "synthetic",
                        }
                    ],
                },
            }
        ),
    )

    def list(self) -> tuple[Resource, ...]:
        return (self.report,)

    def show(self, key: str) -> Resource:
        assert key == self.report.id
        return self.report

    def export(self, key: str, target: Path, *, expected: str) -> None:
        del key, target, expected
        raise AssertionError("Read-only screenshots")


def screenshot(app: App[None], *labels: str) -> bytes:
    svg = app.export_screenshot(title="llm-recipes / synthetic example")
    text = " ".join(check_bar(app, snapshot=svg).split())
    for label in labels:
        assert label in text, (label, text)
    # Rich embeds optional web fonts. Documentation must render without remote requests.
    svg = re.sub(r"@font-face\s*\{[^}]*\}", "", svg)
    svg = re.sub(r"terminal-\d+", "terminal", svg)
    assert not re.search(r"(?:url\(|href=)[\s'\"]*https?://", svg)
    return ("\n".join(line.rstrip() for line in svg.splitlines()) + "\n").encode()


async def capture(root: Path) -> dict[str, bytes]:
    images: dict[str, bytes] = {}
    location = StorageLocation(
        Path("/mnt/ai/llm-recipes"), 604 << 30, "ext4", Path("/mnt/ai"), 1, 2
    )

    def refuse_initialization(selected: StorageLocation) -> str:
        raise AssertionError("Read-only screenshots")

    chooser = StorageApp(location.path, lambda _: location, refuse_initialization)
    async with chooser.run_test(size=(80, 24)) as pilot:
        await chooser.workers.wait_for_complete()
        assert chooser.focused is chooser.field
        await pilot.pause()
        images["storage"] = screenshot(chooser, "604 GiB", "ext4", "Initialize", "Cancel")
    backend = launcher(
        None, False, authority=root / "authority", host=Hardware(root), run=External()
    )
    store = backend.store.initialize()
    examples = Examples()
    examples.current = replace(examples.current, store=store)
    welcome = Welcome(store, (DEVICE,), 64 << 30, 256 << 30, ())
    reports = SampleReports()
    performance = Performance(store, (), examples, reports)
    app = LauncherApp(
        examples,
        operations=examples,
        profiles=replace(backend.editor(), welcome=lambda: welcome),
        runtimes=backend.runtimes(),
        performance=performance,
        cleanup=backend.cleanup(),
        authenticate=lambda: None,
    )
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(pilot, wait_for_idle=True)
        images["first-launch"] = screenshot(
            app,
            "Build a runtime",
            "Import a model",
            "Create a profile",
            "Import a profile",
            "256.00 GiB free",
        )
        examples.profiles = (
            Row(
                "writer",
                "2",
                "Writer",
                "Check preparation",
                "Local GGUF / strata v0.2.28",
                (("service", "127.0.0.1:8000 / writer"), ("settings", '{"context":8192}')),
                ("prepare", "start"),
            ),
            Row("chat", "1", "Research", "Prepared / recheck at Start", "EXL3 / tabbyapi v1.6.7"),
            Row("notes", "3", "Notes", "Check preparation", "RAD / radiance v2.9.0"),
        )
        await pilot.press("r")
        await settle(pilot, wait_for_idle=True)
        images["dashboard"] = screenshot(app, "Writer", "Research", "Notes", "Prepare")
        await pilot.press("p")
        await settle(pilot, wait_for_idle=True)
        assert app.focused is app.screen.query_one("#review-back")
        images["preparation"] = screenshot(
            app,
            "Prepare writer / r2",
            "Download base",
            "Build image",
            "Convert model",
            "Cost and access",
            "Disk peak ~96 GiB",
            "network required",
            "GPU at start: unknown",
            "No service will start",
            "Approve preparation",
        )
        await pilot.press("escape")
        assert await pilot.click(app.tabs.get_tab("instances"))
        await settle(pilot, wait_for_idle=True)
        images["blocked"] = screenshot(app, "Inspection unavailable", "foreground authentication")
        assert await pilot.click(app.tabs.get_tab("jobs"))
        await settle(pilot, wait_for_idle=True)
        app.reads.stop()
        report = reports.report
        await app.push_screen(
            Results(
                app.reads, performance, False, target=Target(store, report.id, report.fingerprint)
            )
        )
        await settle(pilot, wait_for_idle=True)
        images["result"] = screenshot(app, "Benchmark results", "12 ms", "Incomplete evidence")
        await pilot.press("escape")
        await settle(pilot, wait_for_idle=True)
        app.reads.stop()
        mode = removal.STORAGE
        value = removal.request(mode, (report.id,))
        selected = Step(
            removal.CLEANUP,
            report.id,
            (("kind", "report"), ("label", report.label), ("references", "[]")),
            size=8192,
            access=("docker",),
        )
        assert app.commands
        await app.push_screen(
            ReviewScreen(
                app.reads,
                app.commands,
                Target(store, mode, "1"),
                False,
                lambda: removal.review(store, value, (selected,)),
                operation=value.operation,
                subject=LABELS[mode],
            )
        )
        await settle(pilot, wait_for_idle=True)
        images["removal"] = screenshot(app, "Remove selected items", "cannot be undone", "8192 B")

    jobs = Jobs()
    jobs.job = replace(
        jobs.job,
        review=Review("local", "prepare", "writer", STEPS),
        state=JobState.RUNNING,
        started_at=1_750_000_000,
        actions=("cancel", "reconcile"),
        progress=(
            Progress("succeeded"),
            Progress("running", "Building image"),
            Progress("unstarted"),
        ),
    )
    jobs.current = replace(jobs.current, store="local")
    services = Services()
    services.rows = (replace(service(FIRST), label="Writer", state="Ready"),)
    services.history = ("Loading model shards", "Context: 8192 tokens", "Ready for requests")
    app = LauncherApp(jobs, operations=jobs)
    app.theme = "textual-light"
    with patch.object(detail, "time", SimpleNamespace(time=lambda: 1_750_000_125)):
        async with app.run_test(size=(80, 24)) as pilot:
            assert await pilot.click(app.tabs.get_tab("jobs"))
            await settle(pilot, wait_for_idle=True)
            assert app.focused is app.table
            await pilot.press("enter")
            await settle(pilot, wait_for_idle=True)
            images["running-job"] = screenshot(app, "Elapsed: 02:05", "Building image", "More")
    app = LauncherApp(services, instances=services)
    app.theme = "textual-light"
    async with app.run_test(size=(80, 24)) as pilot:
        assert await pilot.click(app.tabs.get_tab("instances"))
        await settle(pilot, wait_for_idle=True)
        assert app.focused is app.table
        await pilot.press("enter")
        await settle(pilot, wait_for_idle=True)
        images["logs"] = screenshot(app, "Logs", "Ready for requests", "Following")
    return images


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--output", type=Path, default=DEFAULT)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Rendering requires assertions")
    with TemporaryDirectory() as root:
        env = {f"XDG_{k}_HOME": f"{root}/{k}" for k in ("DATA", "STATE", "CACHE", "CONFIG")}
        with patch.dict(os.environ, {**env, "HOME": root, "TERM": "xterm-256color"}, clear=True):
            images = asyncio.run(capture(Path(root)))
    stale = False
    if args.check:
        for path in sorted(args.output.glob("*.svg")):
            if path.stem not in images:
                print(f"Unexpected screenshot: {path}", file=sys.stderr)
                stale = True
    for name, image in images.items():
        path = args.output / f"{name}.svg"
        if args.check:
            if not path.is_file() or path.read_bytes() != image:
                print(
                    f"Regenerate {path} with python -m scripts.generate_screenshots",
                    file=sys.stderr,
                )
                stale = True
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
