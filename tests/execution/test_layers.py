import json
from importlib.resources import files

import pytest

from llm_recipes.application.runtimes.download import Download
from llm_recipes.infrastructure.images.layers import estimate

PLATFORM = "linux/amd64"
DEV_CONFIG = "sha256:86150958395b43592b22ff5f9b765cc5079ebfa67e81b4a62f0e4078704ada5e"
PYTORCH_CONFIG = "sha256:ba831047651b53d2f2b3b014447979f176252fbf48ab2541e7ee831ade550c8f"


def _base(family: str) -> str:
    manifest = files("llm_recipes") / "runtime_contexts" / family / "manifest.json"
    (reference,) = json.loads(manifest.read_bytes())["bases"]
    assert isinstance(reference, str)
    return reference


def _unexpected_probe(reference: str) -> None:
    raise AssertionError(reference)


def test_estimate_returns_zero_when_no_bases_need_pulling() -> None:
    assert estimate((), "unknown", _unexpected_probe) == Download(0, 0)


def test_estimate_skips_cache_when_no_layers_are_shared() -> None:
    pulls = (_base("radiance"),)

    assert estimate(pulls, PLATFORM, _unexpected_probe) == Download(460_016_955, 460_016_955)


@pytest.mark.parametrize(
    ("family", "other", "config", "expected"),
    [
        ("strata", "tabbyapi", PYTORCH_CONFIG, Download(9_458_617_209, 9_428_823_986)),
        ("tabbyapi", "strata", DEV_CONFIG, Download(12_518_961_170, 12_489_167_947)),
    ],
)
def test_estimate_discounts_shared_layer_once_when_other_config_matches(
    family: str, other: str, config: str, expected: Download
) -> None:
    reference = _base(family)
    probes: list[str] = []

    def cached(candidate: str) -> str:
        probes.append(candidate)
        return config

    result = estimate((reference, reference), PLATFORM, cached)

    assert result == expected
    assert probes == [_base(other)]


@pytest.mark.parametrize("config", [None, "", "malformed", DEV_CONFIG, PYTORCH_CONFIG + " "])
def test_estimate_keeps_full_bound_when_other_config_is_unverified(config: str | None) -> None:
    pulls = (_base("strata"),)

    result = estimate(pulls, PLATFORM, lambda _: config)

    assert result == Download(9_458_617_209, 9_458_617_209)


def test_estimate_counts_unique_layers_when_pulls_overlap() -> None:
    pulls = (_base("strata"), _base("tabbyapi"), _base("radiance"), _base("strata"))

    result = estimate(pulls, PLATFORM, _unexpected_probe)

    assert result == Download(22_407_802_111, 22_407_802_111)


def test_estimate_returns_unknown_without_probes_when_any_reference_is_unreviewed() -> None:
    pulls = (_base("strata"), _base("tabbyapi").replace("rocm/", "mirror/"))

    assert estimate(pulls, PLATFORM, _unexpected_probe) is None


@pytest.mark.parametrize("reference", ["rocm/pytorch@sha256:" + "0" * 64, "rocm/pytorch:latest"])
def test_estimate_returns_unknown_when_repository_matches_but_pin_does_not(reference: str) -> None:
    assert estimate((reference,), PLATFORM, _unexpected_probe) is None


def test_estimate_returns_unknown_without_probes_when_platform_is_unreviewed() -> None:
    assert estimate((_base("strata"),), "linux/arm64", _unexpected_probe) is None
