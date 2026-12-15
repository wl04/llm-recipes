from dataclasses import replace

import pytest

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.application.runtimes.updates import (
    Availability,
    Candidate,
    Impact,
    Profile,
    Releases,
    Status,
    compare,
    resolve,
)
from llm_recipes.domain.contracts import Problem, Reason

CURRENT = Runtime("a" * 64, "strata", "v9", "linux/amd64", "gfx1100", ("mtp",), "v1")
NEXT = replace(CURRENT, bundle="b" * 64, release="v10", compatibility="v2")
BETA = replace(CURRENT, bundle="c" * 64, release="v11-beta")
OLD = Candidate(CURRENT, 9, True, True, "stable-feed")
NEW = Candidate(NEXT, 10, True, True, "stable-feed")
PREVIEW = Candidate(BETA, 11, False, True, "beta-feed")
RELEASES = Releases(
    "strata", "linux/amd64", "gfx1100", ("mtp",), Availability.FRESH, (OLD, NEW, PREVIEW)
)


def test_resolve_selects_latest_compatible_stable_when_feed_is_unsorted() -> None:
    incompatible = replace(NEW, rank=12, compatible=False, runtime=replace(NEXT, release="v12"))
    releases = replace(RELEASES, candidates=(PREVIEW, NEW, incompatible, OLD))

    assert resolve(releases) == NEW
    assert resolve(releases, CURRENT) == OLD
    assert resolve(releases, BETA) == PREVIEW


@pytest.mark.parametrize(
    "target",
    [
        replace(NEXT, family="radiance"),
        replace(NEXT, platform="linux/arm64"),
        replace(NEXT, architecture="gfx9"),
        replace(NEXT, features=()),
    ],
)
def test_resolve_ignores_other_targets_when_feed_mixes_families_or_build_variants(
    target: Runtime,
) -> None:
    releases = replace(RELEASES, candidates=(OLD, replace(NEW, runtime=target)))

    assert resolve(releases) == OLD
    with pytest.raises(Problem):
        resolve(releases, target)


def test_resolve_refuses_replacement_when_pin_disappears_on_refresh() -> None:
    refreshed = replace(
        RELEASES, candidates=(NEW, replace(OLD, runtime=replace(CURRENT, bundle="d" * 64)))
    )

    with pytest.raises(Problem) as error:
        resolve(refreshed, CURRENT)

    assert error.value.reason == Reason.MISSING


def test_compare_lists_exact_consumers_without_switching_when_update_is_available() -> None:
    profiles = (Profile("z", CURRENT), Profile("other", NEXT), Profile("a", CURRENT))
    effect = Impact(("weights",), ("projector",), True, True)

    def project(profile: Profile, proposal: Runtime) -> Impact | None:
        assert profile.runtime == CURRENT
        assert proposal == NEXT
        return effect if profile.id == "a" else None

    available, current = compare((CURRENT, NEXT), RELEASES, profiles, project)

    assert available.status == Status.AVAILABLE
    assert available.proposal == NEW
    assert [(row.profile, row.impact) for row in available.profiles] == [("a", effect), ("z", None)]
    assert current.status == Status.CURRENT
    assert current.proposal == NEW
    assert tuple(row.profile for row in current.profiles) == ("other",)
    assert profiles[0].runtime == CURRENT


def test_compare_reports_unknown_impacts_when_preparation_evidence_absent() -> None:
    (comparison,) = compare((CURRENT,), RELEASES, (Profile("a", CURRENT),))

    assert comparison.status == Status.AVAILABLE
    assert comparison.profiles[0].impact is None


def test_compare_reports_pinned_only_when_family_has_no_latest_resolver() -> None:
    pin = replace(CURRENT, family="radiance")
    candidate = replace(OLD, runtime=pin)
    releases = replace(
        RELEASES, family="radiance", availability=Availability.PINNED_ONLY, candidates=(candidate,)
    )

    (comparison,) = compare((pin,), releases, ())

    assert comparison.status == Status.PINNED_ONLY
    assert resolve(releases, pin) == candidate
    with pytest.raises(Problem) as error:
        resolve(releases)
    assert error.value.reason == Reason.UNSUPPORTED


@pytest.mark.parametrize(
    ("releases", "reason"),
    [
        (replace(RELEASES, availability=Availability.STALE), Reason.CHANGED),
        (replace(RELEASES, availability=Availability.UNAVAILABLE), Reason.UNAVAILABLE),
        (replace(RELEASES, candidates=(PREVIEW,)), Reason.UNSUPPORTED),
        (replace(RELEASES, candidates=(OLD, replace(NEW, compatible=None))), Reason.UNCERTAIN),
        (replace(RELEASES, candidates=(NEW, replace(OLD, rank=10))), Reason.CONFLICT),
    ],
)
def test_compare_explains_unresolved_latest_when_evidence_is_incomplete(
    releases: Releases, reason: Reason
) -> None:
    (comparison,) = compare((CURRENT,), releases, (Profile("pin", CURRENT),))

    assert comparison.status == Status.CANNOT_COMPARE
    assert comparison.proposal is None
    assert comparison.reason
    assert comparison.profiles[0].profile == "pin"
    with pytest.raises(Problem) as error:
        resolve(releases)
    assert error.value.reason == reason


@pytest.mark.parametrize("installed", [BETA, replace(CURRENT, release="unknown")])
def test_compare_never_suggests_downgrade_when_installed_is_newer_or_unranked(
    installed: Runtime,
) -> None:
    (comparison,) = compare((installed,), RELEASES, ())

    assert comparison.status == Status.CANNOT_COMPARE
    assert comparison.proposal is None
