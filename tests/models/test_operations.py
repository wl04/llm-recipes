import sys
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from tests.models.fixtures import gguf
from tests.models.import_fixture import queue_import


def test_cli_resume_starts_detached_child_with_exact_approved_local_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    app = launcher(None, True, authority=authority)
    child = (
        "from pathlib import Path; import sys; from llm_recipes.worker import main; "
        "raise SystemExit(main(sys.argv[2:], authority=Path(sys.argv[1])))"
    )
    monkeypatch.setattr(
        type(app),
        "_worker_command",
        lambda self: (sys.executable, "-I", "-c", child, str(authority)),
    )
    app.store.initialize()
    source = tmp_path / "weights.gguf"
    source.write_bytes(gguf("tiny"))
    args = ["--offline", "--json", "models", "import", str(source), "--symlink"]
    receipt = queue_import(app, source, "recover")

    assert main(["--offline", "--json", "jobs", "resume", receipt.job_id], authority=authority) == 0

    deadline = time.monotonic() + 8
    while (job := app.jobs.inspect_job(receipt.job_id)).state in (
        JobState.RUNNING,
        JobState.QUEUED,
    ):
        if time.monotonic() > deadline:
            pytest.fail(f"Worker did not finish: {job.state}")
        time.sleep(0.02)
    assert job.state == JobState.SUCCEEDED
    source.unlink()
    status = main(
        [*args, "--approve", job.review.digest, "--submission-id", "recover"], authority=authority
    )
    assert status == 0
    assert len(app.jobs.recent()) == 1


def test_acquire_blocks_exact_missing_files_before_any_offline_request(tmp_path: Path) -> None:
    from tests.models.test_downloads import FILE

    source = tmp_path / "pin.json"
    source.write_text(canonical({"schema": 1, "files": [asdict(FILE)]}))
    app = launcher(None, True, authority=tmp_path / "fixed")
    app.store.initialize()
    ops = app.operations()

    review = ops.preview(
        Request("models.acquire", str(source), offline=True), app.observe(Workspace.MODELS)
    )

    assert FILE.name in review.blockers[0]
    with pytest.raises(Problem):
        ops.approve(review, "offline")
    assert not app.jobs.recent()


def test_install_registers_materialized_release_without_executing_helpers(tmp_path: Path) -> None:
    from tests.runtimes.test_bundles import FILES, write_manifest

    source = tmp_path / "staged"
    for name, (role, content) in FILES.items():
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        path.chmod(0o755 if role == "helper" else 0o644)
    sha = write_manifest(source)
    app = launcher(None, True, authority=tmp_path / "fixed")
    identity = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    request = Request("runtimes.install", str(source), (("digest", sha),), True)
    review = ops.preview(request, app.observe(Workspace.RUNTIMES))
    receipt = ops.approve(review, "install")
    assert isinstance(receipt, Receipt)

    result = app.run_worker(receipt.job_id, 1)

    assert result.state == JobState.SUCCEEDED
    (release,) = Catalog(app.store, identity).list(Kind.RELEASE)
    assert sha in release.payload
    assert not Catalog(app.store, identity).list(Kind.INSTALLATION)
    assert app.observe(Workspace.RUNTIMES).rows[0].label == "strata"
    family = app.observe(Workspace.RUNTIMES).rows[0]
    assert dict(family.details)["releases"] == 1
    assert dict(family.details)["installations"] == 0
    assert app.materials(identity).release(release.id).sha256 == sha
    assert app.diagnose("runtime", family.key)[0].reason is None
    helper = app.store.roots.data / "bundles" / sha / next(iter(FILES))
    helper.chmod(0o600)
    assert app.diagnose("runtime", family.key)[0].reason == Reason.CHANGED


def test_reconcile_registers_only_a_verified_release_after_publication_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.runtimes.test_bundles import FILES, write_manifest

    source = tmp_path / "staged"
    for name, (role, content) in FILES.items():
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        path.chmod(0o755 if role == "helper" else 0o644)
    sha = write_manifest(source)
    app = launcher(None, True, authority=tmp_path / "fixed")
    identity = app.store.initialize()
    ops = app.operations(spawn=lambda *_: None)
    request = Request("runtimes.install", str(source), (("digest", sha),), True)
    review = ops.preview(request, app.observe(Workspace.RUNTIMES))
    receipt = ops.approve(review, "install")
    assert isinstance(receipt, Receipt)

    def interrupt(*_: object) -> None:
        raise Problem(Reason.UNCERTAIN, "Interrupted publication")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "publish", interrupt)
        uncertain = app.run_worker(receipt.job_id, 1)
    assert uncertain.state == JobState.UNCERTAIN
    assert not Catalog(app.store, identity).list(Kind.RELEASE)
    source.rename(tmp_path / "offline")

    final = ops.reconcile(uncertain.id, uncertain.revision)

    assert final.state == JobState.SUCCEEDED
    (release,) = Catalog(app.store, identity).list(Kind.RELEASE)
    assert dict(final.progress[0].outputs)["release"] == release.id
    assert release.ownership is None
