from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from llm_recipes.application.runtimes.acquisition import (
    Facts,
    Image,
    Published,
    Runtime,
    Scope,
    Strategy,
    execute,
    preview,
)
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Problem, Reason

BASE = "example.org/base@sha256:" + "a" * 64
PUBLISHED = "example.org/final@sha256:" + "b" * 64
BUILT_ID = "sha256:" + "c" * 64
PUBLISHED_ID = "sha256:" + "d" * 64
BASE_ID = "sha256:" + "e" * 64
BUNDLE = Bundle(
    Path("/managed") / ("f" * 64),
    "f" * 64,
    "strata",
    "1.2",
    "linux/amd64",
    "gfx1100",
    ("mtp",),
    "strata-v1",
    (BASE,),
    (),
    256,
)
RUNTIME = Runtime.from_bundle(BUNDLE)
SCOPE = Scope("unix:///var/run/docker.sock", "daemon", "direct")
BUILT = Image(SCOPE.daemon, BUILT_ID, BUNDLE.platform, None, RUNTIME)
FINAL = Image(SCOPE.daemon, PUBLISHED_ID, BUNDLE.platform, PUBLISHED, RUNTIME)
CACHED = Image(SCOPE.daemon, BASE_ID, BUNDLE.platform, BASE, None)
OFFER = Published(RUNTIME, PUBLISHED, PUBLISHED_ID, "signed-catalog-1", 123)


class Images:
    def __init__(self, facts: Facts) -> None:
        self.facts = facts
        self.result = {image.id: image for image in (BUILT, FINAL, CACHED)}
        self.calls: list[str] = []
        self.fail_pull = False
        self.bundle = BUNDLE

    def verify(self, expected: str) -> Bundle:
        assert expected == BUNDLE.sha256
        return self.bundle

    def snapshot(self, bundle: Bundle) -> Facts:
        assert bundle == self.bundle
        return self.facts

    def inspect(self, scope: Scope, image_id: str) -> Image:
        assert scope == SCOPE
        return self.result[image_id]

    def pull(self, scope: Scope, reference: str, platform: str) -> str:
        assert scope == SCOPE
        assert platform == BUNDLE.platform
        self.calls.append(reference)
        if self.fail_pull:
            raise Problem(Reason.FAILED, "Pull failed")
        return PUBLISHED_ID if reference == PUBLISHED else BASE_ID

    def build(
        self,
        scope: Scope,
        bundle: Bundle,
        bases: tuple[Image, ...],
        *,
        network: Literal["none"],
        pull: Literal[False],
    ) -> str:
        assert scope == SCOPE
        assert bundle == BUNDLE
        assert bases == (CACHED,)
        assert network == "none"
        assert pull is False
        self.calls.append("build")
        return BUILT_ID


@pytest.mark.parametrize(
    ("strategy", "local", "published", "steps", "calls", "result"),
    [
        (Strategy.AUTO, (BUILT,), OFFER, ("reuse-image",), [], BUILT),
        (Strategy.AUTO, (FINAL,), None, ("reuse-image",), [], FINAL),
        (Strategy.AUTO, (), OFFER, ("pull-image",), [PUBLISHED], FINAL),
        (Strategy.AUTO, (), None, ("pull-base", "build-image"), [BASE, "build"], BUILT),
        (Strategy.PREBUILT, (BUILT,), OFFER, ("pull-image",), [PUBLISHED], FINAL),
        (Strategy.PREBUILT, (FINAL,), OFFER, ("reuse-image",), [], FINAL),
        (Strategy.BUILD, (FINAL,), OFFER, ("pull-base", "build-image"), [BASE, "build"], BUILT),
        (Strategy.BUILD, (CACHED,), OFFER, ("reuse-base", "build-image"), ["build"], BUILT),
        (Strategy.BUILD, (BUILT,), OFFER, ("reuse-image",), [], BUILT),
    ],
)
def test_execute_uses_only_reviewed_sources_when_strategy_resolves(
    strategy: Strategy,
    local: tuple[Image, ...],
    published: Published | None,
    steps: tuple[str, ...],
    calls: list[str],
    result: Image,
) -> None:
    facts = Facts(SCOPE, local, published)
    images = Images(facts)
    offline = not any(call in (BASE, PUBLISHED) for call in calls)

    review = preview("store", BUNDLE, strategy, offline, facts)
    receipt = execute("store", BUNDLE.sha256, strategy, offline, review.digest, images, images)

    assert receipt == result
    assert tuple(step.kind for step in review.steps) == steps
    assert images.calls == calls
    if "pull-image" in steps:
        assert review.steps[0].size == 123
    if "pull-base" in steps:
        assert review.steps[0].size is None


@pytest.mark.parametrize("published", [None, OFFER])
def test_execute_blocks_remote_effects_when_offline(published: Published | None) -> None:
    facts = Facts(SCOPE, (), published)
    images = Images(facts)
    review = preview("store", BUNDLE, Strategy.AUTO, True, facts)

    with pytest.raises(Problem) as error:
        execute("store", BUNDLE.sha256, Strategy.AUTO, True, review.digest, images, images)

    assert error.value.reason == Reason.BLOCKED
    assert review.blockers
    assert "network" in review.steps[0].access
    assert not images.calls


@pytest.mark.parametrize("published", [None, replace(OFFER, runtime=replace(RUNTIME, release="2"))])
def test_preview_blocks_prebuilt_when_no_trusted_compatible_offer(
    published: Published | None,
) -> None:
    facts = Facts(SCOPE, (BUILT,), published)

    review = preview("store", BUNDLE, Strategy.PREBUILT, False, facts)

    assert review.blockers
    assert not review.steps


@pytest.mark.parametrize(
    "runtime",
    [
        replace(RUNTIME, bundle="0" * 64),
        replace(RUNTIME, release="2"),
        replace(RUNTIME, family="other"),
        replace(RUNTIME, architecture="gfx9"),
        replace(RUNTIME, features=()),
        replace(RUNTIME, compatibility="strata-v2"),
        replace(RUNTIME, platform="linux/arm64"),
    ],
)
def test_preview_ignores_installed_and_published_images_when_identity_differs(
    runtime: Runtime,
) -> None:
    facts = Facts(SCOPE, (replace(BUILT, runtime=runtime),), replace(OFFER, runtime=runtime))

    review = preview("store", BUNDLE, Strategy.AUTO, False, facts)

    assert review.steps[-1].kind == "build-image"


@pytest.mark.parametrize(
    "facts",
    [
        Facts(replace(SCOPE, daemon="other"), (), OFFER),
        Facts(replace(SCOPE, route="cached"), (), OFFER),
        Facts(SCOPE, (), replace(OFFER, reference="example.org/final@sha256:" + "0" * 64)),
        Facts(SCOPE, (), replace(OFFER, evidence="other-proof")),
        Facts(SCOPE, (), replace(OFFER, size=None)),
        Facts(SCOPE, (), None),
    ],
)
def test_execute_requires_new_review_when_registry_or_access_changes(facts: Facts) -> None:
    review = preview("store", BUNDLE, Strategy.AUTO, False, Facts(SCOPE, (), OFFER))
    images = Images(facts)

    with pytest.raises(Problem) as error:
        execute("store", BUNDLE.sha256, Strategy.AUTO, False, review.digest, images, images)

    assert error.value.reason == Reason.CHANGED
    assert not images.calls


@pytest.mark.parametrize(
    "image",
    [
        replace(FINAL, id=BUILT_ID),
        replace(FINAL, daemon="other"),
        replace(FINAL, reference=BASE),
        replace(FINAL, platform="linux/arm64"),
        replace(FINAL, runtime=None),
    ],
)
def test_execute_refuses_receipt_when_post_pull_identity_differs(image: Image) -> None:
    facts = Facts(SCOPE, (), OFFER)
    review = preview("store", BUNDLE, Strategy.AUTO, False, facts)
    images = Images(facts)
    images.result[PUBLISHED_ID] = image

    with pytest.raises(Problem) as error:
        execute("store", BUNDLE.sha256, Strategy.AUTO, False, review.digest, images, images)

    assert error.value.reason == Reason.CHANGED
    assert images.calls == [PUBLISHED]


def test_execute_requires_separate_build_review_when_pull_fails() -> None:
    facts = Facts(SCOPE, (), OFFER)
    review = preview("store", BUNDLE, Strategy.AUTO, False, facts)
    images = Images(facts)
    images.fail_pull = True

    with pytest.raises(Problem) as error:
        execute("store", BUNDLE.sha256, Strategy.AUTO, False, review.digest, images, images)
    with pytest.raises(Problem):
        execute("store", BUNDLE.sha256, Strategy.BUILD, False, review.digest, images, images)

    assert error.value.reason == Reason.FAILED
    assert images.calls == [PUBLISHED]


@pytest.mark.parametrize("local", [(), (CACHED,)])
def test_execute_stops_before_build_when_base_inspection_changes(local: tuple[Image, ...]) -> None:
    facts = Facts(SCOPE, local, None)
    review = preview("store", BUNDLE, Strategy.BUILD, False, facts)
    images = Images(facts)
    images.result[BASE_ID] = replace(CACHED, reference=PUBLISHED)

    with pytest.raises(Problem) as error:
        execute("store", BUNDLE.sha256, Strategy.BUILD, False, review.digest, images, images)

    assert error.value.reason == Reason.CHANGED
    assert "build" not in images.calls


def test_preview_rejects_mutable_tags_when_offered_without_pinned_manifest() -> None:
    with pytest.raises(Problem):
        replace(OFFER, reference="example.org/image:latest")
