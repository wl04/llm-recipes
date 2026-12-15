import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import candidate_admission
import candidate_disposal
import pytest
from candidate_creation import CREATION_RECEIPT
from docker_endpoint import DockerEngine
from job_cleanup import (
    CleanupSelection,
    JobKey,
    apply_job_cleanup,
    resume_job_cleanup,
    review_job_cleanup,
)
from runtime_build_jobs import LABEL_NAMESPACE, BuildScope
from runtime_candidate_tests import read_candidate_tests
from test_candidate_disposal import CandidateDaemon
from test_runtime_build_jobs import IMAGE_ID
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_runtime_candidate_tests import (
    execute_review,
    review,
    supply_local_inputs,
)
from test_runtime_candidate_tests import (
    fake_sudo as fake_sudo,
)
from test_runtime_candidate_tests import (
    read_fixture_mtp_hashes as read_fixture_mtp_hashes,
)
from test_runtime_trial_cli import RECIPES, InstalledCandidate
from test_runtime_trial_cli import candidate as candidate


@pytest.fixture
def tested_build(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> tuple[CleanupSelection, CandidateDaemon]:
    job = candidate.result
    scope = BuildScope(candidate.source, candidate.prefix)
    daemon = CandidateDaemon()
    daemon.image_labels[IMAGE_ID] = {
        f"{LABEL_NAMESPACE}.job": job.identifier,
        f"{LABEL_NAMESPACE}.attempt": str(job.attempt),
        f"{LABEL_NAMESPACE}.plan": job.plan_sha256,
    }
    receipt = {
        "schema": 1,
        "job": job.identifier,
        "attempt": job.attempt,
        "plan": job.plan_sha256,
        "image": IMAGE_ID,
        "daemon": "fake-daemon",
        "endpoint": "unix:///fake.sock",
    }
    (job.attempt_directory(scope) / CREATION_RECEIPT).write_text(json.dumps(receipt))

    @contextmanager
    def connect(engine: DockerEngine, identity: str) -> Iterator[CandidateDaemon]:
        assert engine.endpoint == receipt["endpoint"]
        assert identity == receipt["daemon"]
        yield daemon

    monkeypatch.setattr(candidate_admission, "approved_docker", connect)
    monkeypatch.setattr(candidate_disposal, "approved_docker", connect)
    monkeypatch.setattr(DockerEngine, "identity", lambda self: "fake-daemon")
    monkeypatch.setattr(
        DockerEngine, "resolve_mount_source", lambda self, path: path.resolve(strict=True)
    )
    monkeypatch.setattr(DockerEngine, "observe", lambda self, *args: "")
    supply_local_inputs(candidate)
    candidate.verification.side_effect = None
    result = execute_review(review(candidate, *RECIPES))
    assert [row.status for row in result.outcomes] == ["passed", "passed"]
    return CleanupSelection(
        JobKey("build", scope.prefix, scope.checkout, job.identifier), job.attempt
    ), daemon


def test_discard_candidate_retires_only_generated_trials_after_terminal_batch(
    candidate: InstalledCandidate, tested_build: tuple[CleanupSelection, CandidateDaemon]
) -> None:
    selection, daemon = tested_build
    scope = BuildScope(candidate.source, candidate.prefix)
    batch = read_candidate_tests(scope, candidate.result.identifier)
    trees = [Path(str(state["candidate"])) for state in candidate.states().values()]
    output = candidate.models / "keep"
    output.write_text("not exclusively owned")

    preview = review_job_cleanup(candidate.prefix, (selection,), "candidate")

    assert preview.approvable, preview.items[0].detail
    assert all(tree.is_dir() for tree in trees)
    assert apply_job_cleanup(preview, confirm_exclusive=True) == ()
    assert not daemon.present
    assert not candidate.states()
    assert len(trees) == 2
    assert not any(tree.exists() for tree in trees)
    assert output.read_text() == "not exclusively owned"
    assert read_candidate_tests(scope, candidate.result.identifier) == batch


@pytest.mark.parametrize("unexpected", ["personal.txt", "__pycache__/extra.pyc", ".gitignore"])
def test_discard_candidate_preserves_both_trials_when_one_changes_after_review(
    candidate: InstalledCandidate,
    tested_build: tuple[CleanupSelection, CandidateDaemon],
    unexpected: str,
) -> None:
    selection, daemon = tested_build
    preview = review_job_cleanup(candidate.prefix, (selection,), "candidate")
    assert preview.approvable
    trees = [Path(str(state["candidate"])) for state in candidate.states().values()]
    path = trees[-1] / unexpected
    path.parent.mkdir(exist_ok=True)
    path.write_text("private data")

    with pytest.raises(ValueError, match="review changed"):
        apply_job_cleanup(preview, confirm_exclusive=True)
    assert daemon.present
    assert path.read_text() == "private data"
    assert all(tree.exists() for tree in trees)


def test_resume_disposal_rechecks_receipts_after_removing_one_worktree(
    candidate: InstalledCandidate,
    tested_build: tuple[CleanupSelection, CandidateDaemon],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from candidate_trial_retirement import OwnedTrial

    selection, daemon = tested_build
    preview = review_job_cleanup(candidate.prefix, (selection,), "candidate")
    assert preview.approvable

    def interrupt(self: OwnedTrial) -> None:
        raise OSError("interrupted after removing checkout")

    with monkeypatch.context() as patch:
        patch.setattr(OwnedTrial, "remove_record", interrupt)
        assert apply_job_cleanup(preview, confirm_exclusive=True)
    assert daemon.present
    assert len(candidate.states()) == 2

    assert resume_job_cleanup(candidate.prefix, confirm_exclusive=True) == ()
    assert not candidate.states()
    assert not daemon.present


@pytest.mark.parametrize("interruption", ["checkout", "admin", "replacement"])
def test_resume_disposal_only_removes_approved_subset_after_interrupted_git_removal(
    candidate: InstalledCandidate,
    tested_build: tuple[CleanupSelection, CandidateDaemon],
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    import shutil

    import candidate_trial_retirement as retirement

    selection, daemon = tested_build
    preview = review_job_cleanup(candidate.prefix, (selection,), "candidate")
    assert preview.approvable
    git = retirement._git
    changed: list[Path] = []

    def interrupt(root: Path, *args: str) -> bytes:
        if args[:2] != ("worktree", "remove"):
            return git(root, *args)
        checkout = Path(args[-1])
        if interruption == "admin":
            shutil.rmtree(checkout)
        else:
            path = checkout / ".git"
            path.unlink()
            if interruption == "replacement":
                path.write_text("my file")
            changed.append(path)
        raise OSError("interrupted git removal")

    with monkeypatch.context() as patch:
        patch.setattr(retirement, "_git", interrupt)
        assert apply_job_cleanup(preview, confirm_exclusive=True)
    assert daemon.present

    failures = resume_job_cleanup(candidate.prefix, confirm_exclusive=True)

    if interruption == "replacement":
        assert failures
        assert daemon.present
        assert changed[0].read_text() == "my file"
    else:
        assert not failures
        assert not candidate.states()
        assert not daemon.present
