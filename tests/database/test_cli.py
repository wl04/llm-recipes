import json
from pathlib import Path

import pytest

from llm_recipes.cli import main
from llm_recipes.domain.contracts import Review, Step
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.paths import Roots


def test_jobs_read_refuses_to_create_missing_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = main(["jobs", "list", "--json"], authority=tmp_path / "test")

    assert status == 3
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "missing"
    assert not list(tmp_path.iterdir())


def test_init_persists_isolated_authority_for_subsequent_cli_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "test"
    assert main(["init", "--json"], authority=authority) == 0
    store = Store(Roots.resolve(), authority)
    assert json.loads(capsys.readouterr().out)["result"]["store"] == store.identity()
    receipt = Jobs(store).admit(Review(store.identity(), "build", "a", (Step("build", "a"),)), "s")

    status = main(["jobs", "show", receipt.job_id, "--json"], authority=authority)

    assert status == 0
    job = json.loads(capsys.readouterr().out)["result"]
    assert job["review"]["store"] == store.identity()
    assert job["state"] == "queued"
    assert "resume_queued" in job["actions"]


def test_cancel_rechecks_reviewed_revision_after_concurrent_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store(Roots.resolve(), tmp_path / "test")
    review = Review(store.initialize(), "build", "a", (Step("build", "a"),))
    jobs = Jobs(store)
    receipt = jobs.admit(review, "s")
    jobs.claim(receipt.job_id, 1, "worker", review.digest)

    status = main(
        ["jobs", "cancel", receipt.job_id, "--revision", "1", "--json"], authority=store.authority
    )

    assert status == 3
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "changed"
    assert jobs.inspect_job(receipt.job_id).state == "running"
    assert jobs.inspect_job(receipt.job_id).revision == 2
