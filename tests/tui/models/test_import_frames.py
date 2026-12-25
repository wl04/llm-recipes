"""Pair mounted import reviews and a running receipt with pinned Proposal C frames."""

import asyncio
import json
import shlex
from hashlib import sha256
from pathlib import Path
from threading import Event

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.domain.contracts import Step
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.storage import import_transfer
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from scripts.ui_preview import SIZES, load_screens
from scripts.ui_preview.contract import contract
from scripts.ui_preview.layout import Run, render
from scripts.ui_preview.review import DESIGN, TEMPLATES
from tests.models.fixtures import split_gguf
from tests.tui.models.test_import_gguf import setup_import, use_action, wait_for_text
from tests.tui.navigation import focus_control, select_workspace
from tests.tui.reviews.test_proposal_c import caption_cell, painted_runs, reference_palette
from tests.tui.reviews.visual import compare, measure
from tests.tui.reviews.visual_report import MODES, REVISION, image
from tests.tui.shell.test_shell import check_bar, screen_text
from tests.tui.waits import wait_until

FRAME_IDS = ("I05", "I05M", "I07", "I09")
REFERENCE_SHA256 = "5569dd2331df025304cd57f3a65fcd18fb43e5c0bfa1ac9c1bf956adf70c32f5"
MODEL_NAME = "Atlas Desk Q6"
COPY_CHUNK_BYTES = 64


@pytest.fixture(scope="module")
def proposal_c() -> tuple[dict[tuple[str, int], Run], str]:
    deck = load_screens(DESIGN / "screens.toml")
    css = (TEMPLATES / "terminal.css").read_text(encoding="utf-8")
    frames = {
        (key, width): render(deck[key], width, height)
        for key in FRAME_IDS
        for width, height in SIZES.items()
    }
    payload = css + "".join(frame.html + frame.plain for frame in frames.values())
    assert sha256(payload.encode()).hexdigest() == REFERENCE_SHA256, (
        f"Import reference differs from {REVISION}"
    )
    return frames, css


def sample_palette(
    importer: ImportModel,
    svg: str,
    key: str,
    focused_action: str,
    palette: dict[str, str],
    *,
    mono: bool,
) -> tuple[dict[str, dict[str, object]], bool]:
    label = "Back" if focused_action == "back" else "View job"
    focus = importer.query_one(f"#import_gguf-{focused_action}", ActionButton)
    roles = [("focus", label, focus.content_region, "on-focus", "focus")]
    if key == "I05":
        approve = importer.query_one("#import_gguf-approve_copy", ActionButton)
        roles.append(("primary", "Approve copy", approve.content_region, "ink", "accent"))
    elif key == "I05M":
        roles.append(("move_warning", "Move removes", importer.viewport.region, "warn", "panel"))
    else:
        roles.append(("active_progress", "Overall:", importer.viewport.region, "blue", "panel"))
    samples: dict[str, dict[str, object]] = {}
    reverse_focus = False
    for role, caption, region, ink, fill in roles:
        try:
            cell = caption_cell(svg, caption, region)
        except AssertionError:
            cell = None
        style = importer.get_style_at(*cell) if cell is not None else None
        if role == "focus":
            reverse_focus = bool(style and style.reverse)
        if not mono:
            foreground = style.color.get_truecolor().hex if style and style.color else None
            background = style.bgcolor.get_truecolor().hex if style and style.bgcolor else None
            samples[role] = {
                "cell": cell,
                "expected": (palette[ink], palette[fill]),
                "observed": (foreground, background),
                "matches": (foreground, background) == (palette[ink], palette[fill]),
            }
    return samples, reverse_focus


def capture_frame(
    output: Path,
    importer: ImportModel,
    proposal: Run,
    css: str,
    mode: str,
    focused_action: str,
    facts: tuple[str, ...],
) -> None:
    """Save the raw comparison before enforcing the launcher's interaction contract."""
    app = importer.app
    svg = app.export_screenshot()
    output.with_suffix(".svg").write_text(svg, encoding="utf-8")
    output.with_suffix(".proposal.txt").write_text(proposal.plain + "\n", encoding="utf-8")
    output.with_suffix(".html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        f"<title>{output.name} · Import comparison</title><style>{css}"
        "main {display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:1em}"
        "section {container-type:inline-size} pre {line-height:1.204; padding:0; border-radius:0}"
        "img {width:100%; height:auto}</style>"
        f"<main><section><h2>Proposal C · {REVISION[:8]}</h2>"
        f'<pre class="{mode}" style="font-size:{100 / (app.size.width * 0.6021)}cqw">'
        f"{proposal.html}</pre></section>"
        f'<section><h2>Mounted Textual</h2><img alt="{output.name} mounted frame" '
        f'src="data:image/svg+xml;base64,{image(svg)}"></section></main>',
        encoding="utf-8",
    )
    expected = contract(proposal)
    palette = reference_palette("light" if mode == "light" else "dark")
    mono = mode == "mono"
    observed = measure(app.screen, painted_runs(svg), palette, mono=mono)
    bar = importer.query_one(ActionBar)
    targets = {}
    for button in bar.buttons:
        if button.display:
            x, y = map(int, button.region.center)
            hit, _ = importer.get_widget_at(x, y)
            targets[button.item.id] = {
                "region": tuple(button.region),
                "visible_region": tuple(importer.find_widget(button).visible_region),
                "center": (x, y),
                "hit": hit.id,
                "enabled": not button.disabled,
            }
    text = " ".join(screen_text(svg).split())
    missing = [fact for fact in facts if fact not in text]
    focus = importer.query_one(f"#import_gguf-{focused_action}", ActionButton)
    markers = observed["roles"].get("focus", [])
    samples, reverse_focus = sample_palette(
        importer, svg, output.name, focused_action, palette, mono=mono
    )
    output.with_suffix(".json").write_text(
        json.dumps(
            {
                "frame": output.name,
                "revision": REVISION,
                "reference_set_sha256": REFERENCE_SHA256,
                "size": tuple(app.size),
                "mode": mode,
                "fixture": "Two synthetic local GGUF shards in north/shards and south/shards",
                "expected": expected,
                "observed": observed,
                "deviations": compare(expected, observed, mono=mono),
                "focus": {
                    "expected_control": focus.id,
                    "actual_control": importer.focused.id if importer.focused else None,
                    "painted_spans": markers,
                    "reverse": reverse_focus,
                },
                "hit_targets": targets,
                "overflow": [item.id for item in bar.layout_result.overflow],
                "clipping": {
                    "required_facts": facts,
                    "missing_facts": missing,
                    "viewport_scroll": tuple(importer.viewport.scroll_offset),
                    "viewport_max_scroll": (
                        importer.viewport.max_scroll_x,
                        importer.viewport.max_scroll_y,
                    ),
                },
                "palette_ink_fill": samples,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    check_bar(app, snapshot=svg)
    assert importer.focused is focus
    assert markers
    assert not missing, (output.name, missing)
    assert not importer.viewport.scroll_offset.x
    assert importer.viewport.max_scroll_x == 0
    for action, target in targets.items():
        assert target["region"] == target["visible_region"], (action, target)
        assert target["hit"] == action.replace(".", "-"), (action, target)
    if mono:
        assert app.no_color
        assert reverse_focus
    else:
        assert not app.no_color
        assert samples["focus"]["matches"]
        if output.name == "I05":
            assert samples["primary"]["matches"]


async def dismiss_cancellation(pilot: Pilot[None], importer: ImportModel, job_id: str) -> None:
    await wait_for_text(pilot, "Cancel this Job?")
    confirmation = pilot.app.screen
    text = check_bar(pilot.app)
    assert job_id in text
    assert "Keep running" in text
    assert confirmation.focused is confirmation.query_one("#cancel-back")
    await pilot.press("enter")
    assert pilot.app.screen is importer


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES.items(), ids=[f"{w}x{h}" for w, h in SIZES.items()])
@pytest.mark.parametrize("mode", MODES)
def test_import_frames_keep_review_facts_and_same_running_receipt_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proposal_c: tuple[dict[tuple[str, int], Run], str],
    size: tuple[int, int],
    mode: str,
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    frames, css = proposal_c
    backend, app = setup_import(tmp_path)
    app.theme = "textual-light" if mode == "light" else "textual-dark"
    first = tmp_path / "north/shards/atlas-00001-of-00002.gguf"
    second = tmp_path / "south/shards/atlas-00002-of-00002.gguf"
    first_bytes, second_bytes = split_gguf(0), split_gguf(1)
    for source, payload in ((first, first_bytes), (second, second_bytes)):
        source.parent.mkdir(parents=True)
        source.write_bytes(payload)
    paths = shlex.join((str(first), str(second)))
    total = len(first_bytes) + len(second_bytes)
    paused, release = Event(), Event()
    report = Jobs.report_import

    def pause_second_shard(jobs: Jobs, intent: str, step: Step, count: int) -> None:
        report(jobs, intent, step, count)
        if Path(step.target).name == second.name and count == COPY_CHUNK_BYTES:
            paused.set()
            assert release.wait(20), "Pilot did not release the second shard"

    # Use the production copy and transaction; hold the worker after reporting an actual chunk.
    monkeypatch.setattr(import_transfer, "_CHUNK_BYTES", COPY_CHUNK_BYTES)
    monkeypatch.setattr(Jobs, "report_import", pause_second_shard)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            await pilot.press("alt+i")
            importer = app.screen
            assert isinstance(importer, ImportModel)
            importer.query_one(Input).value = paths
            await wait_for_text(pilot, "Choose a transfer mode")
            importer.query_one("#import-model-name", Input).value = MODEL_NAME
            await wait_for_text(pilot, f"Model: {MODEL_NAME}")
            await wait_for_text(pilot, "Choose a transfer mode")

            async def capture(key: str, focus: str, *facts: str) -> None:
                async with asyncio.timeout(5):
                    await pilot.wait_for_scheduled_animations()
                capture_frame(
                    tmp_path / key, importer, frames[key, size[0]], css, mode, focus, facts
                )

            async def review_copy() -> None:
                await use_action(pilot, "copy")
                await wait_for_text(pilot, "Review copy")
                await use_action(pilot, "review_copy", pointer=False)
                await wait_for_text(pilot, "Approve copy")

            await review_copy()
            await capture(
                "I05",
                "back",
                "Register as: Atlas␠Desk␠Q6",
                "Destination:",
                f"Copy: {total} B",
                "originals stay",
                "Register one model. No overwrite.",
                "Approve copy",
                "Details",
            )
            await pilot.press("enter")
            await wait_for_text(pilot, "Transfer methods")
            assert not backend.jobs.recent()

            await use_action(pilot, "move", pointer=False)
            await wait_for_text(pilot, "Review move")
            await use_action(pilot, "review_move", pointer=False)
            await wait_for_text(pilot, "Approve move")
            await capture(
                "I05M",
                "back",
                "Register as: Atlas␠Desk␠Q6",
                "Source directories: 2",
                f"north/shards/{first.name}",
                f"south/shards/{second.name}",
                "Destination:",
                "Move removes 2 original paths",
                "Register one model. No overwrite.",
                "Approve move",
                "Details",
            )
            await use_action(pilot, "back")
            await wait_for_text(pilot, "Transfer methods")
            assert first.is_file()
            assert second.is_file()
            assert not backend.jobs.recent()

            await review_copy()
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            operations = backend.operations(job_id=job.id)
            worker = asyncio.create_task(asyncio.to_thread(operations.run, job.id, job.revision))
            try:
                await wait_until(pilot, paused.is_set, "copy paused on shard 2")
                running = backend.jobs.inspect_job(job.id)
                assert running.state == JobState.RUNNING
                assert [step.state for step in running.progress] == [
                    "succeeded",
                    "running",
                    "unstarted",
                ]
                assert running.progress[1].completed == COPY_CHUNK_BYTES
                await wait_for_text(pilot, "Running")
                assert app.focused is importer.query_one("#import_gguf-back")
                receipt = importer.receipt
                assert receipt is not None
                assert receipt.job_id == job.id
                view_job = importer.query_one("#import_gguf-job", ActionButton)
                await focus_control(pilot, view_job, key="tab")
                progress = (
                    "Running",
                    "Shard 2 of 2",
                    f"Overall: {len(first_bytes) + COPY_CHUNK_BYTES} / {total} B",
                    "Steps: 1 / 3 succeeded",
                    "Back does not cancel the import.",
                    "View job",
                    job.id,
                    "More",
                )
                await capture("I07", "job", *progress)
                scroll = importer.viewport.scroll_offset

                await pilot.press("enter")
                await wait_for_text(pilot, job.id)
                assert app.screen.id == "job"
                await pilot.press("escape")
                await wait_for_text(pilot, "View job")
                assert importer.active
                assert importer.receipt == receipt
                assert importer.viewport.scroll_offset == scroll
                assert importer.query_one(Input).value == paths
                assert importer.query_one("#import-model-name", Input).value == MODEL_NAME
                assert "Approve copy" not in check_bar(app)
                await capture("I09", "job", *progress)

                cancel = importer.query_one("#import_gguf-cancel", ActionButton)
                assert not cancel.display
                await use_action(pilot, "more")
                await wait_for_text(pilot, "Cancel job…")
                menu = app.screen.query_one(OptionList)
                index = menu.get_option_index(cancel.item.id)
                await pilot.press("home", *(["down"] * index), "enter")
                await dismiss_cancellation(pilot, importer, job.id)
                await pilot.press("c")
                await dismiss_cancellation(pilot, importer, job.id)
                await use_action(pilot, "back")
                assert app.screen is not importer
                continued = backend.jobs.inspect_job(job.id)
                assert continued.state == JobState.RUNNING
                assert not continued.cancel_requested
            finally:
                release.set()
                finished = await worker
            assert finished.state == JobState.SUCCEEDED
            assert first.read_bytes() == first_bytes
            assert second.read_bytes() == second_bytes
            assert len(backend.jobs.recent()) == 1

    asyncio.run(exercise())
