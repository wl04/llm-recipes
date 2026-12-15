import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Never, cast

import pytest

from llm_recipes.domain.contracts import Problem, Review, Step
from llm_recipes.domain.json_input import document


@pytest.mark.parametrize("value", [True, False, 1.0, -1])
def test_step_rejects_noninteger_or_negative_size(value: object) -> None:
    with pytest.raises(Problem):
        Step("build", "image", size=cast(int, value))


@pytest.mark.parametrize("value", [True, 1.0, 2])
def test_review_rejects_invalid_schema_type_or_version(value: object) -> None:
    with pytest.raises(Problem):
        Review("s", "build", "image", (Step("build", "i", size=0),), schema=cast(int, value))


@pytest.mark.parametrize("field", ["steps", "claims", "blockers", "warnings", "access", "requires"])
def test_approval_refuses_mutable_input_sequence(field: str) -> None:
    step = Step("build", "image", size=0)
    review = Review("store", "build", "x", (step,))
    value = step if field in ("access", "requires") else review

    changes = {field: [step] if field == "steps" else ["a"]}
    with pytest.raises(Problem):
        replace(value, **cast(dict[str, Never], changes))


@pytest.mark.parametrize("kind", ["fifo", "deep"])
@pytest.mark.integration
def test_paths_rejects_unsafe_settings_with_bounded_diagnostic(tmp_path: Path, kind: str) -> None:
    config = tmp_path / "config/llm-recipes/settings.toml"
    config.parent.mkdir(parents=True)
    if kind == "fifo":
        os.mkfifo(config)
    else:
        config.write_text("a." * 4000 + "b = 1")

    for command in (
        (sys.executable, "-I", "-m", "llm_recipes"),
        (str(Path(sys.executable).with_name("llm-recipes")),),
    ):
        result = subprocess.run(
            [*command, "paths", "--json"],
            capture_output=True,
            timeout=2,
            check=False,
        )

        assert result.returncode == 2
        assert document(result.stdout)["schema"] == 1
        assert not result.stderr
