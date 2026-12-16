from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from tests.instances.external import RuntimeHost


def preview(app: Launcher, request: Request) -> Review:
    return app.operations().preview(request, app.observe(Workspace.JOBS))


def approve(app: Launcher, review: Review, key: str) -> str:
    receipt = app.operations(spawn=lambda *_: None).approve(review, key)
    assert isinstance(receipt, Receipt)
    return receipt.job_id


def install(app: Launcher, path: Path) -> str:
    path.mkdir()
    bundle = strata.stage(
        Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts/strata", path
    )
    request = Request("runtimes.install", str(path), (("digest", bundle.sha256),))
    key = approve(app, preview(app, request), "install")
    installed = app.run_worker(key, 1)
    assert installed.state == JobState.SUCCEEDED
    path.rename(path.with_name("inaccessible"))
    return str(dict(installed.progress[0].outputs)["release"])


@pytest.mark.parametrize("offline_base", [True, False])
def test_build_reviews_network_and_reuses_only_verified_installation_after_restart(
    tmp_path: Path,
    offline_base: bool,
) -> None:
    run = RuntimeHost(base=offline_base)
    app = launcher(None, False, authority=tmp_path / "authority", run=run)
    store = app.store.initialize()
    request = Request("runtimes.build", install(app, tmp_path / "source"))
    offline = replace(app, offline=True)

    blocked = preview(offline, request)
    plan = preview(app, request)

    assert blocked.blockers
    assert not plan.blockers
    assert not run.effects
    assert all("network" in step.access for step in plan.steps)
    assert "codeload.github.com" in str(plan.steps[-1].inputs)
    assert dict(plan.facts)["transfer_bytes"] is None
    assert dict(plan.facts)["peak_disk"]
    key = approve(app, plan, "build")
    result = app.run_worker(key, 1)
    assert result.state == JobState.SUCCEEDED
    assert run.effects == (["build"] if offline_base else ["pull", "build"])
    reopened = launcher(None, True, authority=tmp_path / "authority", run=run)
    catalog = reopened.materials(store).models.catalog
    (installation,) = catalog.list(Kind.INSTALLATION)
    assert dict(installation.inputs)["release"] == request.target
    assert installation.ownership
    ready = preview(reopened, request)
    assert not ready.blockers
    assert not ready.steps
    assert "verified" in str(dict(ready.facts)["resources"])
    run.bundle = "f" * 64
    with pytest.raises(Problem) as error:
        preview(reopened, request)
    assert error.value.reason == Reason.CHANGED


def test_build_recovers_lost_acknowledgement_from_exact_label_without_repeating(
    tmp_path: Path,
) -> None:
    run = RuntimeHost(base=True, lose_build=True)
    app = launcher(None, False, authority=tmp_path / "authority", run=run)
    app.store.initialize()
    request = Request("runtimes.build", install(app, tmp_path / "source"))
    key = approve(app, preview(app, request), "lost")

    pending = app.run_worker(key, 1)

    assert pending.state == JobState.UNCERTAIN
    resumed = app.operations().reconcile(key, pending.revision)
    assert resumed.state == JobState.SUCCEEDED
    assert run.effects == ["build"]
    assert not preview(app, request).steps
