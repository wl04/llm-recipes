"""Scratch cleanup cannot delete approval, Docker images, or retry evidence."""

from pathlib import Path

import pytest
from build_scratch import CONTEXT_RECEIPT
from build_scratch_cleanup import (
    ScratchCleanupReview,
    apply_scratch_cleanup,
    review_scratch_cleanup,
)
from docker_endpoint import DockerEngine
from removal_entries import RemovalEntry
from runtime_build_jobs import read_successful_runtime_build, run_runtime_build
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout


@pytest.fixture(autouse=True)
def private_build_context_modes(runtime_checkout: Path) -> None:
    # Keep copied scratch eligible on workstations with a group-writable umask.
    for directory in runtime_checkout.glob("runtimes/*/container"):
        for path in (directory, *directory.rglob("*")):
            if path.is_dir():
                path.chmod(path.stat().st_mode & ~0o022)


def _unmounted(paths: tuple[Path, Path], prefix: Path) -> None:
    assert all(path.is_relative_to(prefix) for path in paths)


def test_apply_scratch_cleanup_preserves_build_approval(runtime_checkout: Path) -> None:
    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    review = review_scratch_cleanup(scope, job.identifier)

    apply_scratch_cleanup(review, check_mounts=_unmounted)

    assert not review.entry.path.exists()
    assert not review.entry.quarantine.exists()
    assert (review.entry.path.parent / CONTEXT_RECEIPT).exists()
    assert read_successful_runtime_build(scope, job.identifier)[1] == job


def test_review_scratch_cleanup_refuses_legacy_context(runtime_checkout: Path) -> None:
    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    (job.attempt_directory(scope) / CONTEXT_RECEIPT).unlink()

    with pytest.raises(ValueError, match="No recorded ownership"):
        review_scratch_cleanup(scope, job.identifier)

    assert (job.attempt_directory(scope) / "container/Dockerfile").exists()


def test_apply_scratch_cleanup_refuses_changes_during_inspection(runtime_checkout: Path) -> None:
    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    review = review_scratch_cleanup(scope, job.identifier)
    added = review.entry.path / "unreviewed"

    def mounted(paths: tuple[Path, Path], prefix: Path) -> None:
        _unmounted(paths, prefix)
        added.write_text("not approved for deletion")

    with pytest.raises(ValueError, match="Build context changed"):
        apply_scratch_cleanup(review, check_mounts=mounted)

    assert added.read_text() == "not approved for deletion"


def test_apply_scratch_cleanup_recovers_the_exact_detached_copy(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import build_scratch_cleanup as cleanup

    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild(exit_code=1)
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    review = review_scratch_cleanup(scope, job.identifier)
    save = cleanup._save

    def interrupt(review: cleanup.ScratchCleanupReview, entry: RemovalEntry) -> None:
        if entry.state == "detached":
            raise OSError("interrupted after detachment")
        save(review, entry)

    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "_save", interrupt)
        with pytest.raises(OSError, match="interrupted after detachment"):
            apply_scratch_cleanup(review, check_mounts=_unmounted)

    assert not review.entry.path.exists()
    assert review.entry.quarantine.is_dir()
    with pytest.raises(ValueError, match="Finish build scratch cleanup before retrying"):
        run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    assert len(docker.commands) == 1

    recovery = review_scratch_cleanup(scope, job.identifier)
    assert recovery.resuming
    assert recovery.entry.quarantine == review.entry.quarantine
    apply_scratch_cleanup(recovery, check_mounts=_unmounted)

    assert not review.entry.quarantine.exists()
    run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    assert len(docker.commands) == 2


def test_apply_scratch_cleanup_refuses_unreviewed_file_added_after_detachment(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import build_scratch_cleanup as cleanup

    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    review = review_scratch_cleanup(scope, job.identifier)
    injected = review.entry.quarantine / "external.txt"
    save = cleanup._save

    def inject(review: ScratchCleanupReview, entry: RemovalEntry) -> None:
        save(review, entry)
        if entry.state == "detached":
            injected.write_text("unreviewed")

    monkeypatch.setattr(cleanup, "_save", inject)
    with pytest.raises(ValueError, match="Unreviewed build scratch entry"):
        apply_scratch_cleanup(review, check_mounts=_unmounted)

    assert injected.read_text() == "unreviewed"


def test_apply_scratch_cleanup_inspects_docker_using_a_present_scope(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    import build_scratch_cleanup as cleanup

    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild()
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    review = review_scratch_cleanup(scope, job.identifier)
    engine = Mock()
    monkeypatch.setattr(DockerEngine, "current", lambda *, interactive: engine)
    linux = Mock()
    monkeypatch.setattr(cleanup, "require_unmounted_paths", linux)

    def bindings(paths: tuple[Path, ...], *, prefix: Path, current: object) -> tuple[()]:
        assert paths == (review.entry.path.parent,)
        assert all(path.resolve(strict=True) == path for path in paths)
        assert prefix == scope.prefix
        assert current is engine
        return ()

    monkeypatch.setattr(cleanup, "inspect_recorded_bindings", bindings)

    apply_scratch_cleanup(review)

    linux.assert_called_with((review.entry.path, review.entry.quarantine))
    assert not review.entry.path.exists()
