from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import radiance, strata, tabbyapi
from llm_recipes.application.runtimes.bundles import Bundle, parse_manifest
from llm_recipes.domain.contracts import Problem, Reason

FIXTURES = Path(__file__).with_name("fixtures")


def test_build_rejects_packaged_dockerfile_with_strata_v0_2_28_sources(tmp_path: Path) -> None:
    previous = parse_manifest(
        tmp_path,
        (FIXTURES / "strata-v0.2.28.json").read_bytes(),
        "319a84e41f84adb9a32ab1320a1c5d6efcec9622b674ff6b87e6de802fb787a5",
        "linux/amd64",
    )
    source = Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts/strata"
    packaged = strata.stage(source, tmp_path)
    recipe = next(item for item in packaged.files if item.path == "Dockerfile")
    mixed = tuple(recipe if item.path == "Dockerfile" else item for item in previous.files)

    with pytest.raises(Problem) as error:
        strata.build(replace(previous, files=mixed))

    assert error.value.reason == Reason.CHANGED
    assert error.value.resource == "Dockerfile"


@pytest.mark.parametrize(
    ("fixture", "digest", "build", "network"),
    [
        (
            "strata-v0.2.28",
            "319a84e41f84adb9a32ab1320a1c5d6efcec9622b674ff6b87e6de802fb787a5",
            strata.build,
            (
                "https://archive.ubuntu.com/ubuntu noble,noble-updates main,universe",
                "https://security.ubuntu.com/ubuntu noble-security main,universe",
                "https://pypi.org/simple",
                "https://files.pythonhosted.org",
                "https://codeload.github.com/Niko1221/Strata/tar.gz/e654c31512de7dce66cd767c210ffb28d8e26fb9",
                "https://codeload.github.com/ggml-org/llama.cpp/tar.gz/3cf03257f219afbe7334045ff7c6a06ac68c627d",
            ),
        ),
        (
            "tabbyapi-v1.6.7",
            "c2c67225eee563acf8fd9faa262cfe9f4342d6224f2f37ee203a95aa9a77798a",
            tabbyapi.build,
            (
                "https://pypi.org/simple",
                "https://files.pythonhosted.org",
                "https://codeload.github.com/theroyallab/tabbyAPI/tar.gz/8f92fac5d9307bf1e09668c3715b32ff46ad0333",
                "https://codeload.github.com/turboderp-org/exllamav3/tar.gz/8c593e4e5c88da76a4aaf8f1b1838bb7c1fce4e0",
            ),
        ),
        (
            "radiance-v2.9.0",
            "87963e2ce7dcef504d2fdbeb59883fdb08877bb4a3a0e097e2a8b5fbd65b4fc7",
            radiance.build,
            (),
        ),
    ],
)
def test_build_preserves_review_inputs_for_previous_release(
    tmp_path: Path,
    fixture: str,
    digest: str,
    build: Callable[[Bundle], strata.Build | tabbyapi.Build | radiance.Build],
    network: tuple[str, ...],
) -> None:
    manifest = (FIXTURES / f"{fixture}.json").read_bytes()
    bundle = parse_manifest(tmp_path, manifest, digest, "linux/amd64")

    plan = build(bundle)

    assert plan.recipe == "Dockerfile"
    assert plan.network == network
    assert plan.size is plan.scratch is None
