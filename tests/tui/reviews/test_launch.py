from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Row
from llm_recipes.domain.contracts import Review, Scalar, Step, canonical
from llm_recipes.tui.reviews.launch import start_delta, start_details, start_panels

pytestmark = pytest.mark.policy

IMAGE = "sha256:" + "b" * 64
INSTALLATION = "9edb" * 16
DEVICE = "gpu:host:0000:04:00.0"
PROFILE = Row(
    "desk",
    "3",
    "Local",
    "Prepared / recheck at Start",
    "model.gguf / strata v0.2.33",
    (("model", "variant-id"), ("release", "release-id")),
)


def launch(**changes: Scalar) -> Review:
    facts: dict[str, Scalar] = {
        "profile_revision": 3,
        "profile_name": "Local",
        "device": DEVICE,
        "daemon": "daemon-a",
        "port": 5190,
        "served_id": "local-api",
        "image": IMAGE,
        "references": canonical({**dict(PROFILE.details), "installation": INSTALLATION}),
        "settings": canonical({"context": 8192, "mtp": False, "vision": True, "compat_bf16": True}),
        "launch": canonical(
            {
                "command": [
                    "/runtime/start",
                    "--model",
                    "/model",
                    "8192",
                    "vision",
                    "plain",
                    "local-api",
                ],
                "container_port": 8000,
                "gpu": {"gfx": "gfx1201", "render": "/dev/dri/renderD130", "vram_bytes": 16 << 30},
                "mounts": [{"target": "/model/model.gguf"}, {"target": "/model/projector"}],
            }
        ),
        "argv": canonical(
            ["container", "create", "--tmpfs", "/tmp:rw", "--device", "/dev/kfd:/dev/kfd:rw"]
        ),
        **changes,
    }
    inputs = tuple(facts.items())
    access = ("docker", "gpu", "direct", "loopback-publish", "egress-unrestricted")
    return Review(
        "store", "instances.start", "desk", (Step("start", "desk", inputs, access=access),), inputs
    )


def test_start_panels_show_the_reviewed_service_and_access_for_a_saved_profile() -> None:
    panels = start_panels(launch(), PROFILE)

    service = "\n".join((panels.caption, *panels.effects))
    for value in (
        "Local",
        "r3",
        "model.gguf",
        "Strata v0.2.33",
        "8,192 tokens",
        "CPU vision on",
        "MTP off",
        DEVICE,
        "gfx1201",
        "16 GiB",
        INSTALLATION[:12],
        IMAGE[:19],
    ):
        assert value in service
    api = "\n".join(panels.target_rows)
    for value in (
        "http://127.0.0.1:5190/v1",
        "local-api",
        "daemon-a",
        "direct",
        "read-only",
        "outbound",
        "until stopped",
    ):
        assert value in api
    assert "Ready" not in api
    for rows in (panels.effects, panels.target_rows):
        assert 4 <= len(rows) <= 5
        assert sum((len(row) + 55) // 56 for row in rows) <= 6
        assert all(len(row) <= 76 for row in rows)


@pytest.mark.parametrize(
    "profile", [None, replace(PROFILE, revision="2"), replace(PROFILE, key="other")]
)
def test_start_panels_use_reviewed_ids_without_matching_profile_labels(profile: Row | None) -> None:
    panels = start_panels(launch(settings=canonical({"context": 4096})), profile)

    service = "\n".join(panels.effects)
    assert "variant-id" in service
    assert "release-id" in service
    assert "model.gguf" not in service
    assert "Strata" not in service
    assert "4,096 tokens" in service
    assert "vision" not in service
    assert "MTP" not in service


def test_start_details_preserve_full_identities_and_container_arguments_for_review() -> None:
    review = launch()

    evidence = start_details(review)

    for fact in (
        IMAGE,
        INSTALLATION,
        "variant-id",
        "release-id",
        "daemon-a",
        DEVICE,
        "gfx1201",
        "/dev/kfd",
        "/dev/dri/renderD130",
        "127.0.0.1:5190 → 8000/tcp",
        "outbound",
        "/model/projector",
        "read-only",
        "/runtime/start --model /model 8192 vision plain local-api",
        "compat_bf16",
        "direct",
    ):
        assert fact in evidence
    assert str(dict(review.facts)["argv"]) in evidence


def test_start_delta_shows_the_port_and_other_changes_before_approval() -> None:
    previous = launch()
    current = launch(port=5280, profile_revision=4, device="gpu:second", image="sha256:" + "c" * 64)

    changes = "\n".join(start_delta(previous, current))

    assert "Port: 5190 → 5280" in changes
    assert "Revision: 3 → 4" in changes
    assert "GPU" in changes
    assert "gpu:second" in changes
    assert "Image" in changes


def test_start_panels_keep_pci_visible_with_a_host_digest_and_long_model_label() -> None:
    device = "gpu:" + "abcd" * 16 + ":0000:04:00.0"
    review = launch(device=device)
    profile = replace(PROFILE, summary="x" * 200 + ".gguf / strata v0.2.33")

    panels = start_panels(review, profile)

    assert all(len(row) <= 76 for row in panels.effects)
    assert any("0000:04:00.0" in row for row in panels.effects)
    assert device in start_details(review)


def test_start_panels_show_draft_and_access_from_the_reviewed_tabbyapi_launch() -> None:
    review = launch(settings=canonical({"context": 4096, "draft": True, "cache_bits": 4}))
    step = replace(
        review.steps[0],
        access=("docker", "gpu", "cached", "loopback-publish", "egress-unrestricted"),
    )

    panels = start_panels(replace(review, steps=(step,)))

    assert any("Draft on" in row and "4-bit KV cache" in row for row in panels.effects)
    assert any("cached sudo" in row for row in panels.target_rows)
