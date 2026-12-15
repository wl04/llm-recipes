import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_providers import configured
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui


@pytest.mark.parametrize(
    ("family", "setting", "role"),
    [("strata", "vision", "projector"), ("strata", "mtp", "mtp"), ("tabbyapi", "draft", "draft")],
)
def test_prepare_distinguishes_missing_from_disabled_assets_in_cli_and_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, setting: str, role: str
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, family, run, monkeypatch)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    disabled = call(tmp_path, "prepare", profile.id)
    before = json.loads(dict(disabled["facts"])["resources"])
    assert [row["state"] for row in before if row["role"] == role] == ["disabled"]
    draft = replace(profile.draft, settings=((setting, True),))
    backend.profiles().edit(profile.id, 1, draft)

    review = call(tmp_path, "prepare", profile.id)

    resources = json.loads(dict(review["facts"])["resources"])
    (asset,) = [row for row in resources if row["role"] == role]
    assert asset["state"] == "missing"
    assert asset["reason"]
    assert asset["remedy"]
    assert any(asset["remedy"] in item for item in review["blockers"])
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            screen = app.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission
            assert screen.submission.review.digest == review["digest"]
            assert asset["remedy"] in str(screen.body.content)
            assert f"{role}: {asset['key']} / missing" in str(screen.evidence.content)
            assert not screen.query_one("#review-prepare").display

    asyncio.run(exercise())
    assert not run.effects
