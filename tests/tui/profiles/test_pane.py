"""Profile desk decisions and observed service evidence, without a mounted app."""

from dataclasses import replace

import pytest
from rich.console import Console

from llm_recipes.application.contracts import InstanceKey, Job, JobState, Progress, Row
from llm_recipes.application.runtimes.capacity import Capacity
from llm_recipes.application.runtimes.docker_build import PROVISIONING_WARNINGS
from llm_recipes.application.runtimes.download import Download
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.domain.contracts import Problem, Reason, Review, Step, canonical
from llm_recipes.tui.reviews.view import StartPreview
from llm_recipes.tui.workspaces.instances.identity import Launch
from llm_recipes.tui.workspaces.jobs.launch import StartProgress
from llm_recipes.tui.workspaces.profiles.pane import profile_pane
from tests.tui.reviews.test_launch import DEVICE, PROFILE, launch

pytestmark = pytest.mark.policy

SAVED = replace(PROFILE, details=(*PROFILE.details, ("service", "127.0.0.1:5190 / local-api")))
START = StartPreview(launch(), SAVED, "", "", "Estimated VRAM 12.25 GiB / 16 GiB")
URL = "http://127.0.0.1:5190/v1"
LIVE = Row(
    "instance",
    "1",
    "Local",
    "Ready",
    URL,
    (("profile", "desk"), ("profile_revision", 3), ("port", 5190), ("served_id", "local-api")),
    ("connect",),
)


def preparation() -> BuildPreview:
    identity = {"revision": 3, "device": DEVICE, "engine": {"route": "direct", "daemon": "local"}}
    estimate = {"fit": "fits", "allocations": [{"device": DEVICE, "bytes": 12 << 30}]}
    review = Review(
        "store",
        "prepare",
        "desk",
        (
            Step("pull-base", "base", access=("docker", "network")),
            Step("build-image", "image", access=("docker", "network")),
            Step("convert", "asset", (("role", "pack"),), access=("gpu",)),
        ),
        (
            ("identity", canonical(identity)),
            ("resources", canonical([{"role": "model", "state": "verified"}])),
            ("estimate", canonical(estimate)),
            ("peak_disk", 192 << 30),
            ("additional_disk", 192 << 30),
        ),
        warnings=(*PROVISIONING_WARNINGS, "Limited headroom"),
    )
    return BuildPreview(review, Capacity(240 << 30, layout="shared"), Download(10 << 30, 8 << 30))


def test_profile_pane_shows_missing_effects_and_observed_allowances_before_prepare() -> None:
    pane = profile_pane(SAVED, "grey50", prepare=preparation())

    assert pane.state == "Needs preparation"
    assert "No service will start" in pane.message
    for value in (
        "Download base",
        "Build image",
        "Convert model",
        "GPU access",
        "Reuse verified model",
        "~192 GiB",
        "240 GiB free (shared)",
        "Base up to 8 GiB",
        "build downloads unknown",
        "Docker",
        "direct",
        DEVICE,
        "~12 GiB",
        "Limited headroom",
        "disk use may be higher",
    ):
        assert value in pane.body.plain
    assert URL not in pane.body.plain


def test_profile_pane_distinguishes_unknown_observations_and_blockers_before_prepare() -> None:
    review = replace(preparation().review, blockers=("Docker unavailable",))

    pane = profile_pane(SAVED, "grey50", prepare=BuildPreview(review))

    assert "Docker unavailable" in pane.message
    assert pane.tone == "warning"
    assert "cannot verify free space" in pane.body.plain
    assert "Base metadata missing" in pane.body.plain


def test_profile_pane_shows_proposed_launch_over_completed_preparation() -> None:
    previous = Job("prep", preparation().review, JobState.SUCCEEDED, 2)
    start = replace(START, warning="Projected use exceeds VRAM")

    pane = profile_pane(SAVED, "grey50", start=start, job=previous)

    assert pane.state == "Prepared"
    for value in (
        "Proposed",
        "127.0.0.1:5190",
        "Model ID local-api",
        "gfx1201",
        DEVICE,
        start.projected,
        "direct",
        "Model files read-only",
        "outbound allowed",
        "8,192 tokens",
        "CPU vision on",
        start.warning,
    ):
        assert value in pane.body.plain
    assert "Connect" not in pane.body.plain


@pytest.mark.parametrize(("width", "height"), [(71, 11), (50, 17)])
def test_profile_pane_keeps_identity_and_decisions_visible_at_workspace_sizes(
    width: int, height: int
) -> None:
    checking = profile_pane(SAVED, "grey50")
    prepare = profile_pane(SAVED, "grey50", prepare=preparation())
    start = profile_pane(SAVED, "grey50", start=START)

    assert checking.state == "Checking"
    for value in ("Local", "r3", "model.gguf", "Strata v0.2.33"):
        assert value in checking.body.plain
    for decision in (prepare, start):
        assert decision.body.plain.startswith(checking.body.plain)
        assert len(decision.body.wrap(Console(), width)) <= height


def test_profile_pane_shows_current_step_and_progress_while_preparing() -> None:
    job = Job(
        "prep",
        preparation().review,
        JobState.RUNNING,
        3,
        (Progress("succeeded"), Progress("running", "Compiling", 1, 4), Progress("pending")),
    )

    pane = profile_pane(SAVED, "grey50", job=job)

    assert "Running" in pane.state
    for value in ("Build image", "Compiling", "1 / 4"):
        assert value in pane.body.plain


def test_profile_pane_withholds_connection_after_successful_start_without_live_evidence() -> None:
    job = Job("start", launch(), JobState.SUCCEEDED, 4)

    pane = profile_pane(SAVED, "grey50", job=job)

    assert pane.state != "Ready"
    assert URL not in pane.body.plain


@pytest.mark.parametrize("state", ["Starting", "Exited", "Model mismatch", "Startup timeout"])
def test_profile_pane_reports_observed_state_when_start_history_is_missing(state: str) -> None:
    live = replace(LIVE, state=state, actions=("logs",))

    pane = profile_pane(SAVED, "grey50", live=live)

    assert pane.state == state
    assert URL not in pane.body.plain
    assert "Logs" in pane.message or state == "Starting"


@pytest.mark.parametrize(
    "live",
    [
        replace(LIVE, state="Starting"),
        replace(LIVE, actions=()),
        replace(LIVE, details=(("profile", "other"), *LIVE.details[1:])),
        replace(LIVE, details=(LIVE.details[0], ("profile_revision", 2), *LIVE.details[2:])),
        replace(LIVE, summary="http://127.0.0.1:5191/v1"),
        replace(LIVE, details=(*LIVE.details[:-1], ("served_id", "other-api"))),
    ],
)
def test_profile_pane_withholds_connection_without_matching_ready_instance(live: Row) -> None:
    pane = profile_pane(SAVED, "grey50", live=live)

    assert pane.state != "Ready"
    assert "http://" not in pane.body.plain
    assert "Model ID" not in pane.body.plain


def test_profile_pane_separates_ready_from_inference_when_live_overrides_start() -> None:
    pane = profile_pane(SAVED, "grey50", live=LIVE, start=START)

    assert pane.state == "Ready"
    assert pane.tone == "success"
    for value in (URL, "Model ID", "local-api", "Inference", "Unknown"):
        assert value in pane.body.plain
    assert "Proposed" not in pane.body.plain


def test_profile_pane_shows_connect_after_matching_ready_observation() -> None:
    job = Job("start", launch(), JobState.SUCCEEDED, 4)
    progress = StartProgress(
        job,
        "Ready",
        "View instance",
        "Expected model advertised: local-api",
        ((URL, ""), ("Inference verification", "Mixed")),
        Launch("store", InstanceKey("socket", "daemon-a", "a" * 64)),
    )

    pane = profile_pane(SAVED, "grey50", progress=progress, prepare=preparation())

    assert pane.state == "Ready"
    for value in (URL, "local-api", "Mixed"):
        assert value in pane.body.plain


def test_profile_pane_names_earlier_revision_when_start_is_uncertain() -> None:
    job = Job("start", launch(profile_revision=2), JobState.UNCERTAIN, 4)
    progress = StartProgress(
        job,
        "Needs a check",
        "The port stays reserved.",
        "The container may already exist",
        (("Do not repeat Start.", ""),),
    )

    pane = profile_pane(SAVED, "grey50", progress=progress)

    assert pane.tone == "warning"
    for value in ("r3", "r2", progress.stage, "Do not repeat Start"):
        assert value in pane.body.plain
    assert URL not in pane.body.plain


def test_profile_pane_shows_safe_problem_instead_of_stale_ready_evidence() -> None:
    problem = Problem(Reason.CHANGED, "Profile\nchanged", remedy="Refresh\x1b[1m profiles")

    pane = profile_pane(SAVED, "grey50", problem=problem, live=LIVE)

    assert pane.tone == "warning"
    assert "Profile changed" in pane.body.plain
    assert "Refresh" in pane.message
    assert "\x1b" not in pane.message + pane.body.plain
    assert URL not in pane.body.plain


def test_profile_pane_preserves_readable_progress_without_connection_while_starting() -> None:
    job = Job("start", launch(), JobState.SUCCEEDED, 4)
    progress = StartProgress(
        job,
        "Starting",
        "Back does not stop the service.",
        "Waiting for local-api",
        (("Expected model advertised", "Not yet"), ("Inference verification", "Unknown")),
        Launch("store", InstanceKey("socket", "daemon-a", "a" * 64)),
    )

    pane = profile_pane(SAVED, "grey50", progress=progress)

    assert pane.state == "Starting"
    assert "Expected model advertised Not yet" in " ".join(pane.body.plain.split())
    assert "Inference verification Unknown" in " ".join(pane.body.plain.split())
    assert URL not in pane.body.plain


def test_profile_pane_withholds_ready_connection_from_an_older_start_revision() -> None:
    job = Job("start", launch(profile_revision=2), JobState.SUCCEEDED, 4)
    progress = StartProgress(
        job,
        "Ready",
        "View instance",
        "Expected model advertised: local-api",
        ((URL, ""), ("Inference verification", "Passed")),
        Launch("store", InstanceKey("socket", "daemon-a", "a" * 64)),
    )

    pane = profile_pane(SAVED, "grey50", progress=progress)

    assert pane.state == "Unconfirmed"
    assert URL not in pane.body.plain
    assert "Passed" not in pane.body.plain


def test_profile_pane_reports_step_failure_when_preparation_fails() -> None:
    job = Job(
        "prep",
        preparation().review,
        JobState.FAILED,
        3,
        (Progress("failed", "Base download interrupted"),),
    )

    pane = profile_pane(SAVED, "grey50", job=job)

    assert pane.tone == "failed"
    assert "Base download interrupted" in pane.body.plain
