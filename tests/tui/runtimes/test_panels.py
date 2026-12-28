"""Compact runtime decisions and release rows for the build workspace."""

import pytest
from rich.cells import cell_len

from llm_recipes.application.runtimes.docker_build import PROVISIONING_WARNINGS
from llm_recipes.domain.contracts import Review, Step, canonical
from llm_recipes.tui.reviews.presentation import build_panels
from llm_recipes.tui.workspaces.runtimes.panels import release_row, requirements

pytestmark = pytest.mark.policy

REGISTER = Step("register-packaged-bundle", "bundle-id")
PULL = Step("pull-base", "base@sha256:abcd", access=("network", "docker"))
BUILD = Step("build-image", "image-id", access=("docker",))


def test_requirements_fit_without_technical_metadata_for_packaged_build() -> None:
    identity = canonical({"engine": {"route": "direct"}, "build_mode": "source recipe"})
    review = Review(
        "store",
        "runtimes.build",
        "release-id",
        (REGISTER, PULL, BUILD),
        (("identity", identity), ("peak_disk", 160 << 30), ("transfer_bytes", None)),
        warnings=PROVISIONING_WARNINGS,
    )

    text = requirements(review, build_panels(review), [], "grey50", "green")

    lines = text.plain.splitlines()
    assert len(lines) <= 6
    assert all(cell_len(line) <= 72 for line in lines)
    assert [" ".join(line.split()) for line in lines] == [
        "Download Size unknown · network required",
        "Disk space ~160 GiB · Disk free: unknown · Use may be higher",
        "Docker Ready · Rechecked at build time",
        "",
        "Register the package, download the base and build the image locally.",
    ]


@pytest.mark.parametrize(
    ("steps", "effect"),
    [
        ((PULL, BUILD), "Download the base and build the image locally."),
        ((REGISTER, BUILD), "Register the package and build the image locally."),
        ((BUILD,), "Build the image locally."),
        ((), "Reuse the verified image."),
    ],
)
def test_requirements_describe_only_planned_effects_for_available_inputs(
    steps: tuple[Step, ...], effect: str
) -> None:
    review = Review("store", "runtimes.build", "release-id", steps)

    text = requirements(review, build_panels(review), [], "grey50", "green")

    assert text.plain.split("\n\n")[1] == effect


def test_requirements_keep_unknowns_notices_and_warnings_when_access_is_unconfirmed() -> None:
    review = Review(
        "store",
        "runtimes.build",
        "release-id",
        (),
        (("transfer_bytes", 0),),
        blockers=("Docker access not confirmed",),
        warnings=("Check the storage limit.",),
    )

    text = requirements(review, build_panels(review), ["Review changed"], "grey50", "green")

    summary = " ".join(text.plain.split())
    assert "Download Size 0 B · network not planned" in summary
    assert "Disk space unknown · Disk free: unknown" in summary
    assert "Docker Access not confirmed" in summary
    assert "Review changed" in summary
    assert "Warning: Check the storage limit." in summary
    assert "Reuse" not in summary
    assert "Ready" not in summary


def test_release_row_aligns_columns_for_wide_and_combining_characters() -> None:
    rows = [
        ("Radiance", "v2.10.1", "Available"),
        ("模組", "v1.0  ·  abcdef12", "Building"),
        ("Cafe\u0301", "版本", "Registered"),
    ]

    labels = [release_row(*row).plain for row in rows]

    for label, (family, version, state) in zip(labels, rows, strict=True):
        assert label.startswith(family)
        assert cell_len(label[: label.index(version)]) == 12
        assert cell_len(label[: label.index(state)]) == 36
        assert label.endswith(state)


def test_release_row_keeps_distinct_versions_when_discriminator_exceeds_column() -> None:
    version = "v1.0  ·  " + "a" * 64

    label = release_row("Strata", version, "Built")

    assert label.plain.endswith(f"{version}  Built")
