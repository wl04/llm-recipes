import asyncio
import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import candidate_admission
import candidate_disposal
import install
import job_cleanup
import pytest
import runtime_build_jobs as builds
import runtime_candidate_tests as candidate_tests
from candidate_creation import CREATION_RECEIPT
from job_cleanup import (
    CleanupSelection,
    JobKey,
    apply_job_cleanup,
    pending_job_cleanup,
    resume_job_cleanup,
    review_job_cleanup,
)
from lifecycle_locks import OperationBusy, data_root_identity, file_guard
from pinned_docker import BoundDocker
from runtime_build_plan import RuntimeBuildPlan, review_trial_installation
from runtime_candidate_tests import CANDIDATE_TEST_JOURNAL
from runtime_selection import Adoption, RuntimePin, SelectionStack, selection_path
from test_runtime_build_jobs import IMAGE_ID, DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from textual.widgets import Button, Static


class CandidateDaemon(DockerBuild, BoundDocker):
    def __init__(self) -> None:
        super().__init__()
        self.removed_images: set[str] = set()
        self.image_labels: dict[str, dict[str, str]] = {}
        self.image_tags: dict[str, list[str]] = {}
        self.digests: list[str] = []
        self.containers: list[dict[str, str]] = []
        self.container_details: dict[str, dict[str, object]] = {}
        self.child = False
        self.interrupt_delete = False
        self.deletions: list[str] = []
        self.connections = 0
        self.late_container_connection = 0

    @property
    def present(self) -> bool:
        return IMAGE_ID not in self.removed_images

    @present.setter
    def present(self, present: bool) -> None:
        if present:
            self.removed_images.discard(IMAGE_ID)
        else:
            self.removed_images.add(IMAGE_ID)

    @property
    def tags(self) -> list[str]:
        return self.image_tags.setdefault(IMAGE_ID, [])

    @tags.setter
    def tags(self, tags: list[str]) -> None:
        self.image_tags[IMAGE_ID] = tags

    def request_result(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, object] | None = None,
        timeout: int = 15,
    ) -> tuple[int, str]:
        assert payload is None
        assert timeout > 0
        if self.labels:
            self.image_labels[self.image_id] = self.labels
        if (method, path) == ("GET", "/containers/json?all=true"):
            return 200, json.dumps(self.containers)
        if method == "GET" and path.startswith("/containers/"):
            return 200, json.dumps(self.container_details[path.split("/")[2]])
        if (method, path) == ("GET", "/images/json?all=true"):
            rows = [
                {"Id": image, "ParentId": ""}
                for image in self.image_labels.keys() - self.removed_images
            ]
            if self.child:
                rows.append({"Id": "sha256:" + "b" * 64, "ParentId": IMAGE_ID})
            return 200, json.dumps(rows)
        for image, labels in self.image_labels.items():
            route = f"/images/{quote(image, safe='')}"
            if (method, path) == ("GET", route + "/json"):
                if image in self.removed_images:
                    return 404, json.dumps({"message": f"No such image: {image}"})
                return 200, json.dumps(
                    {
                        "Id": image,
                        "Config": {"Labels": labels},
                        "RepoTags": self.image_tags.get(image, []),
                        "RepoDigests": self.digests if image == IMAGE_ID else [],
                    }
                )
            if (method, path) == ("DELETE", route + "?force=false&noprune=true"):
                assert image not in self.removed_images
                self.deletions.append(path)
                self.removed_images.add(image)
                if self.interrupt_delete:
                    raise OSError("Lost response after image deletion")
                return 200, json.dumps([{"Deleted": image}])
        raise AssertionError((method, path))


EligibleBuild = tuple[
    CleanupSelection, builds.BuildScope, RuntimeBuildPlan, builds.BuildJob, CandidateDaemon
]


@pytest.fixture
def eligible_build(runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> EligibleBuild:
    import candidate_creation
    from docker_endpoint import DockerEngine

    daemon = CandidateDaemon()
    engine = DockerEngine("unix:///fake.sock", False)

    @contextmanager
    def fake_builder(
        *, enabled: bool, attempt_label: str
    ) -> Iterator[candidate_creation.CandidateBuilder]:
        assert attempt_label.startswith(f"{builds.LABEL_NAMESPACE}.attempt=")
        yield candidate_creation.CandidateBuilder(engine, "fake-daemon", daemon, None)

    @contextmanager
    def fake_connection(engine: DockerEngine, daemon_id: str) -> Iterator[CandidateDaemon]:
        assert (engine.endpoint, daemon_id) == ("unix:///fake.sock", "fake-daemon")
        daemon.connections += 1
        if daemon.connections == daemon.late_container_connection:
            daemon.containers.append({"Id": "c" * 64, "ImageID": IMAGE_ID, "State": "exited"})
        yield daemon

    monkeypatch.setattr(builds, "candidate_builder", fake_builder)
    monkeypatch.setattr(candidate_disposal, "approved_docker", fake_connection)
    monkeypatch.setattr(candidate_admission, "approved_docker", fake_connection)
    scope, plan, job = approval(runtime_checkout)
    completed = builds.run_runtime_build(
        scope, job.identifier, run=daemon.run, capture=daemon.capture
    )
    selected = CleanupSelection(
        JobKey("build", scope.prefix, scope.checkout, job.identifier), completed.attempt
    )
    return selected, scope, plan, completed, daemon


def test_candidate_cleanup_removes_only_receipted_image_for_new_build(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, job, daemon = eligible_build
    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert review.approvable
    assert IMAGE_ID in review.items[0].detail
    assert "retain" in review.items[0].detail
    assert pending_job_cleanup(scope.prefix) is None
    assert not daemon.deletions
    with pytest.raises(ValueError, match="exclusive"):
        apply_job_cleanup(review)
    assert apply_job_cleanup(review, confirm_exclusive=True) == ()
    assert len(daemon.deletions) == 1
    assert builds.read_successful_runtime_build(scope, job.identifier)[1] == job
    assert (job.attempt_directory(scope) / CREATION_RECEIPT).is_file()
    assert pending_job_cleanup(scope.prefix) is None


@pytest.mark.parametrize("retired", [True, False])
def test_candidate_cleanup_accepts_only_retired_pinned_history_when_record_is_unreadable(
    eligible_build: EligibleBuild, retired: bool
) -> None:
    from test_job_cleanup import _pinned_record, _unmounted

    selection, scope, _, _, daemon = eligible_build
    pinned = CleanupSelection(JobKey("pinned-runtime", scope.prefix, None, "a" * 32))
    record = _pinned_record(scope.prefix, pinned.key.identifier)
    if retired:
        history = review_job_cleanup(scope.prefix, (pinned,), "history")
        assert apply_job_cleanup(history, check_mounts=_unmounted) == ()
    else:
        record.write_bytes(b"")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert review.approvable is retired
    if retired:
        assert apply_job_cleanup(review, confirm_exclusive=True) == ()
    assert daemon.present is not retired


def test_candidate_cleanup_blocks_preview_and_replay_when_probe_creation_is_unresolved(
    eligible_build: EligibleBuild,
) -> None:
    from docker_endpoint import DockerEngine
    from serving_engines import pending_device_probe, serving_creations

    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    daemon.late_container_connection = 3
    assert apply_job_cleanup(preview, confirm_exclusive=True)
    daemon.containers.clear()
    engine = DockerEngine("unix:///alias.sock", False)
    with (
        pytest.raises(OSError, match="Lost response"),
        pending_device_probe(scope.prefix, engine, "fake-daemon"),
    ):
        raise OSError("Lost response")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")
    blockers = resume_job_cleanup(scope.prefix, confirm_exclusive=True)

    assert not review.approvable
    assert "probe" in review.items[0].detail
    assert "probe" in blockers[0]
    assert serving_creations(scope.prefix)
    assert not daemon.deletions


@pytest.mark.parametrize(
    ("consumer", "reason"),
    [
        ("tags", "tagged"),
        ("digests", "digest"),
        ("containers", "container"),
        ("child", "child image"),
    ],
)
def test_candidate_cleanup_keeps_image_when_daemon_reports_consumer(
    eligible_build: EligibleBuild, consumer: str, reason: str
) -> None:
    selection, scope, _, _, daemon = eligible_build
    setattr(
        daemon,
        consumer,
        {
            "tags": ["shared:latest"],
            "digests": ["shared@" + IMAGE_ID],
            "child": True,
            "containers": [{"Id": "c" * 64, "ImageID": IMAGE_ID, "State": "exited"}],
        }[consumer],
    )

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert reason in review.items[0].detail
    assert not daemon.deletions


def test_candidate_cleanup_rejects_reference_added_after_preview(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    daemon.tags.append("late:tag")

    with pytest.raises(ValueError, match="review changed"):
        apply_job_cleanup(preview, confirm_exclusive=True)

    assert not daemon.deletions
    assert pending_job_cleanup(scope.prefix) is None


def test_candidate_cleanup_resumes_only_the_interrupted_image_mutation(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, plan, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    daemon.interrupt_delete = True

    assert apply_job_cleanup(preview, confirm_exclusive=True)
    pending = pending_job_cleanup(scope.prefix)
    assert pending is not None
    assert pending.targets[0].state == "deleting"
    assert pending.targets[0].candidate_image == IMAGE_ID
    other = builds.approve_runtime_build(plan)
    with pytest.raises(ValueError, match="exclusive"):
        resume_job_cleanup(scope.prefix, expected_group=pending.identifier)
    assert (
        resume_job_cleanup(scope.prefix, expected_group=pending.identifier, confirm_exclusive=True)
        == ()
    )
    assert len(daemon.deletions) == 1
    assert builds.read_runtime_build(scope, other.identifier)[1] == other
    assert pending_job_cleanup(scope.prefix) is None


@pytest.mark.parametrize("refers_to_candidate", [True, False])
def test_install_fences_only_the_incoming_canonical_reference_during_pending_delete(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch, refers_to_candidate: bool
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    request = daemon.request_result

    def lost_response(
        method: str, path: str, *, payload: dict[str, object] | None = None, timeout: int = 15
    ) -> tuple[int, str]:
        if method == "DELETE":
            raise OSError("Lost DELETE response before the daemon finished")
        return request(method, path, payload=payload, timeout=timeout)

    def snapshot(_checkout: Path, staging: Path) -> None:
        reference = IMAGE_ID if refers_to_candidate else "comfyui:unrelated"
        write_canonical_recipe(staging, reference)
        (staging / "VERSION").write_text('{"repo_commit":"fixture"}')

    monkeypatch.setattr(daemon, "request_result", lost_response)
    assert apply_job_cleanup(preview, confirm_exclusive=True)
    pending = pending_job_cleanup(scope.prefix)
    assert pending is not None
    assert pending.targets[0].state == "deleting"
    with pytest.raises(ValueError, match="pending"):
        job_cleanup.skip_pending_job_cleanup(pending)
    assert pending_job_cleanup(scope.prefix) == pending
    active = scope.prefix / "app"
    active.mkdir()
    marker = active / "original"
    marker.touch()
    monkeypatch.setattr(install, "build_snapshot", snapshot)
    monkeypatch.setenv("HOME", str(scope.prefix / "sandbox-home"))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(scope.prefix / "sandbox-models"))

    if refers_to_candidate:
        with pytest.raises(ValueError, match="reconcile candidate cleanup"):
            install.install(scope.checkout, scope.prefix, force=True, with_dependencies=False)
        assert marker.exists()
        assert not (active / "recipes/unlisted").exists()
    else:
        assert (
            install.install(scope.checkout, scope.prefix, force=True, with_dependencies=False) == 0
        )
        assert (active / "recipes/unlisted").is_dir()

    assert pending_job_cleanup(scope.prefix) == pending


@pytest.mark.parametrize("recovery", ["resume", "skip", "skip-after-interruption"])
def test_resume_job_cleanup_preserves_completed_and_pending_targets_in_reviewed_group(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch, recovery: str
) -> None:
    first, scope, plan, _, daemon = eligible_build
    later: list[CleanupSelection] = []
    second_image, omitted_image = ("sha256:" + digit * 64 for digit in "bd")
    for image in (second_image, omitted_image):
        daemon.image_id = image
        approval = builds.approve_runtime_build(plan)
        built = builds.run_runtime_build(
            scope, approval.identifier, run=daemon.run, capture=daemon.capture
        )
        later.append(
            CleanupSelection(replace(first.key, identifier=built.identifier), built.attempt)
        )
    second, omitted = later
    daemon.image_tags[omitted_image] = ["omitted:tag"]
    preview = review_job_cleanup(scope.prefix, (first, second, omitted), "candidate")
    assert [item.candidate_image for item in preview.items] == [IMAGE_ID, second_image, None]
    request = daemon.request_result
    daemon.interrupt_delete = recovery == "skip-after-interruption"

    def add_consumer_after_first_delete(
        method: str, path: str, *, payload: dict[str, object] | None = None, timeout: int = 15
    ) -> tuple[int, str]:
        if method == "DELETE" and quote(IMAGE_ID, safe="") in path:
            daemon.image_tags[second_image] = ["late:tag"]
        return request(method, path, payload=payload, timeout=timeout)

    monkeypatch.setattr(daemon, "request_result", add_consumer_after_first_delete)

    blockers = apply_job_cleanup(preview, confirm_exclusive=True)

    assert len(blockers) == (2 if daemon.interrupt_delete else 1)
    assert second.key.identifier in blockers[-1]
    pending = pending_job_cleanup(scope.prefix)
    assert pending is not None
    assert [(target.selection, target.state) for target in pending.targets] == [
        (first, "deleting" if daemon.interrupt_delete else "completed"),
        (second, "pending"),
    ]
    if recovery != "resume":
        with pytest.raises(ValueError, match="group changed"):
            job_cleanup.skip_pending_job_cleanup(replace(pending, identifier="0" * 32))
        assert pending_job_cleanup(scope.prefix) == pending
        assert job_cleanup.skip_pending_job_cleanup(pending) == (second,)
        if daemon.interrupt_delete:
            remaining = pending_job_cleanup(scope.prefix)
            assert remaining is not None
            assert [target.state for target in remaining.targets] == ["deleting", "skipped"]
            assert len(daemon.deletions) == 1
            assert resume_job_cleanup(scope.prefix, confirm_exclusive=True) == ()
            daemon.interrupt_delete = False
        assert daemon.removed_images == {IMAGE_ID}
        assert pending_job_cleanup(scope.prefix) is None
        daemon.image_tags.clear()
        next_review = review_job_cleanup(scope.prefix, (omitted,), "candidate")
        assert apply_job_cleanup(next_review, confirm_exclusive=True) == ()
        return
    daemon.image_tags.clear()
    assert review_job_cleanup(scope.prefix, (omitted,), "candidate").approvable
    assert (
        resume_job_cleanup(scope.prefix, expected_group=pending.identifier, confirm_exclusive=True)
        == ()
    )
    assert daemon.deletions == [
        f"/images/{quote(image, safe='')}?force=false&noprune=true"
        for image in (IMAGE_ID, second_image)
    ]
    assert omitted_image not in daemon.removed_images
    assert pending_job_cleanup(scope.prefix) is None


def test_candidate_cleanup_keeps_image_with_dirty_registry_trial_worktree(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    trial = scope.checkout.with_name("unrecorded-trial")
    subprocess.run(
        [
            "git",
            "-C",
            str(scope.checkout),
            "worktree",
            "add",
            "-b",
            "strata-candidate-test",
            str(trial),
        ],
        check=True,
        capture_output=True,
    )
    (trial / "local-changes").write_text("private changes")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "worktree" in review.items[0].detail
    assert (trial / "local-changes").exists()
    assert not daemon.deletions


def install_canonical_recipe(prefix: Path, reference: str) -> None:
    write_canonical_recipe(prefix / "app", reference)


def write_canonical_recipe(application: Path, reference: str) -> None:
    recipe = application / "recipes/unlisted"
    (recipe / "config").mkdir(parents=True)
    (recipe / "catalog.json").write_text('{"status":"archived"}')
    (recipe / "config/launch.json").write_text('{"runtime":"comfyui","port":8188}')
    runtime = application / "runtimes/comfyui"
    (runtime / "scripts").mkdir(parents=True)
    (runtime / "scripts/serve.py").touch()
    (runtime / "runtime.json").write_text(
        json.dumps({"adapter": "comfyui", "engine": "comfyui", "image": reference})
    )


@pytest.mark.parametrize("reference", [IMAGE_ID, IMAGE_ID.removeprefix("sha256:")])
def test_candidate_cleanup_keeps_canonical_image_for_unlisted_archived_recipe(
    eligible_build: EligibleBuild, reference: str
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    install_canonical_recipe(scope.prefix, reference)

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "Canonical recipe uses the image: unlisted" in review.items[0].detail
    with pytest.raises(ValueError, match="review changed"):
        apply_job_cleanup(preview, confirm_exclusive=True)
    assert not daemon.deletions


def test_candidate_cleanup_keeps_canonical_reference_added_before_guarded_delete(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    save = job_cleanup._write_group

    def install_after_review(group: job_cleanup.ApprovedCleanup) -> None:
        save(group)
        with file_guard(scope.prefix / ".install.lock", exclusive=True):
            install_canonical_recipe(scope.prefix, IMAGE_ID)

    monkeypatch.setattr(job_cleanup, "_write_group", install_after_review)

    blockers = apply_job_cleanup(preview, confirm_exclusive=True)

    assert len(blockers) == 1
    assert "Canonical recipe uses the image: unlisted" in blockers[0]
    group = pending_job_cleanup(scope.prefix)
    assert group is not None
    assert group.targets[0].state == "pending"
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_when_canonical_reference_is_redirected(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    config = scope.prefix / "app/recipes/unlisted/config"
    config.mkdir(parents=True)
    (config / "launch.json").symlink_to(scope.prefix / "unreadable.json")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "redirected canonical recipe manifest" in review.items[0].detail
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_when_eligible_checkout_is_dirty(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    assert review_job_cleanup(scope.prefix, (selection,), "candidate").approvable
    (scope.checkout / "local-changes").write_text("private changes")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "dirty registry worktree" in review.items[0].detail
    assert not daemon.deletions


@pytest.mark.parametrize(
    ("state", "mounts", "configured", "blocked"),
    [
        ("exited", [{"Type": "image", "Source": IMAGE_ID}], [], "image mount"),
        ("running", [{"Type": "image", "Source": IMAGE_ID[7:]}], [], "image mount"),
        ("exited", [{"Type": "unknown", "Source": "/tmp/unrelated"}], [], "mount type"),
        ("exited", [{"Type": "image", "Source": "unresolved:latest"}], [], "mount source"),
        ("exited", [], [{"Type": "image", "Source": IMAGE_ID}], "image mount"),
        ("running", None, [], "mount inventory"),
        ("exited", [{"Type": "bind", "Source": "/owned/source"}], [], None),
        ("exited", [{"Type": "image", "Source": "sha256:" + "b" * 64}], [], None),
    ],
)
def test_candidate_cleanup_checks_exact_mount_consumers_on_alternate_primary_image(
    eligible_build: EligibleBuild,
    state: str,
    mounts: object,
    configured: list[dict[str, str]],
    blocked: str | None,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    other_image, container = "sha256:" + "b" * 64, "c" * 64
    daemon.containers = [{"Id": container, "ImageID": other_image, "State": state}]
    daemon.container_details[container] = {
        "Id": container,
        "Image": other_image,
        "Mounts": mounts,
        "HostConfig": {"Mounts": configured},
    }

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert review.approvable == (blocked is None)
    if blocked is not None:
        assert blocked in review.items[0].detail
    assert not daemon.deletions


def reviewed_tests(build: EligibleBuild) -> candidate_tests.CandidateTestReview:
    _, scope, plan, job, _ = build
    app = scope.prefix / "app"
    app.mkdir()
    (app / "VERSION").write_text(
        json.dumps(
            {
                "repo_commit": plan.source.commit,
                "repo_dirty": False,
                "source_checkout": str(scope.checkout),
                "trial_registry": str(plan.source.registry),
            }
        )
    )
    data_root = scope.prefix.parent / "reviewed-data"
    data_root.mkdir()
    assert job.attempt is not None
    return candidate_tests.CandidateTestReview(
        scope,
        plan.family,
        plan.release,
        plan.fingerprint,
        review_trial_installation(plan),
        data_root,
        data_root_identity(data_root),
        (candidate_tests.CandidateRecipeTest("reviewed-recipe", "on", "cpu", (), ()),),
        candidate_tests.CandidateTestAttempt(job.identifier, job.attempt, IMAGE_ID),
    )


@pytest.mark.parametrize("pinned_attempt", [True, False])
def test_approve_candidate_tests_rejects_approval_during_and_after_disposal(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch, pinned_attempt: bool
) -> None:
    selection, scope, _, job, daemon = eligible_build
    review = reviewed_tests(eligible_build)
    if not pinned_attempt:
        review = replace(review, attempt=None)
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    check = candidate_disposal._check_build_histories
    during_disposal = False

    def interleave(candidate: candidate_disposal.CandidateDisposal) -> None:
        nonlocal during_disposal
        check(candidate)
        if pending_job_cleanup(scope.prefix) is not None:
            with pytest.raises(OperationBusy, match="trial"):
                candidate_tests.approve_candidate_tests(review, identifier=job.identifier)
            during_disposal = True

    monkeypatch.setattr(candidate_disposal, "_check_build_histories", interleave)

    assert apply_job_cleanup(preview, confirm_exclusive=True) == ()

    assert during_disposal
    assert not daemon.present
    assert pending_job_cleanup(scope.prefix) is None
    daemon.present = True  # Even the same IID becoming inspectable cannot undo durable intent.
    with pytest.raises(ValueError, match="candidate image disposal"):
        candidate_tests.approve_candidate_tests(review, identifier=job.identifier)
    assert not (scope.job_directory(job.identifier) / CANDIDATE_TEST_JOURNAL).exists()


def test_candidate_cleanup_does_not_delete_when_disposal_intent_cannot_be_saved(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")

    def fail_write(directory: int, name: str, content: bytes) -> None:
        raise OSError("Cannot sync candidate disposal intent")

    monkeypatch.setattr(candidate_admission, "replace_private_record", fail_write)

    blockers = apply_job_cleanup(preview, confirm_exclusive=True)

    assert len(blockers) == 1
    assert "Cannot sync candidate disposal intent" in blockers[0]
    assert daemon.present
    assert not daemon.deletions


def test_approve_candidate_tests_rejects_missing_receipted_image_without_disposal_record(
    eligible_build: EligibleBuild,
) -> None:
    _, scope, _, job, daemon = eligible_build
    review = reviewed_tests(eligible_build)
    daemon.present = False

    with pytest.raises(ValueError, match="candidate image is absent"):
        candidate_tests.approve_candidate_tests(review)

    assert not (scope.job_directory(job.identifier) / CANDIDATE_TEST_JOURNAL).exists()


def test_approve_candidate_tests_leaves_no_journal_directory_for_missing_build(
    eligible_build: EligibleBuild,
) -> None:
    _, scope, _, _, _ = eligible_build
    review = replace(reviewed_tests(eligible_build), attempt=None)
    missing = "f" * 32

    with pytest.raises(ValueError, match="No runtime build job"):
        candidate_tests.approve_candidate_tests(review, identifier=missing)

    assert not scope.job_directory(missing).exists()


def test_candidate_cleanup_keeps_image_when_candidate_test_approval_wins_race(
    eligible_build: EligibleBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection, scope, _, job, daemon = eligible_build
    review = reviewed_tests(eligible_build)
    attempt = job.attempt
    assert attempt is not None
    candidate = candidate_disposal.review_candidate_disposal(scope, job.identifier, attempt)
    save = candidate_tests._save_batch

    def dispose() -> None:
        candidate_disposal.discard_candidate(
            scope,
            job.identifier,
            attempt,
            candidate.image,
            candidate.proof,
            deleting=False,
            record_deleting=lambda: pytest.fail("Disposal must not reach durable intent"),
        )

    def interleave(batch: candidate_tests.CandidateTestBatch) -> candidate_tests.CandidateTestBatch:
        with pytest.raises(OperationBusy, match="trial"):
            dispose()
        return save(batch)

    monkeypatch.setattr(candidate_tests, "_save_batch", interleave)

    approved = candidate_tests.approve_candidate_tests(review)

    assert candidate_tests.read_candidate_tests(scope, job.identifier) == approved
    with pytest.raises(ValueError, match="Candidate-test history"):
        dispose()
    assert not review_job_cleanup(scope.prefix, (selection,), "candidate").approvable
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_when_other_reviewed_data_root_has_execution_marker(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, plan, _, daemon = eligible_build
    other = builds.approve_runtime_build(plan)
    review = replace(reviewed_tests(eligible_build), attempt=None)
    candidate_tests.approve_candidate_tests(review, identifier=other.identifier)
    assert review_job_cleanup(scope.prefix, (selection,), "candidate").approvable
    marker = review.data_root / candidate_tests.CANDIDATE_TEST_EXECUTION_RECORD
    marker.write_text("unreadable execution evidence")

    cleanup = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not cleanup.approvable
    assert "Unreconciled candidate-test execution" in cleanup.items[0].detail
    assert marker.exists()
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_for_unlisted_selection_predecessor(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, plan, _, daemon = eligible_build
    digest = "b" * 64
    remaining = "sha256:" + digest
    record = SelectionStack(
        "not-listed",
        str(plan.source.registry),
        str(scope.prefix / "models"),
        digest,
        RuntimePin("strata", "installed", remaining, digest),
        (
            Adoption(
                str(scope.prefix / "trial-1"),
                digest,
                RuntimePin("strata/releases/v1", "installed", IMAGE_ID, digest),
            ),
            Adoption(
                str(scope.prefix / "trial-2"),
                digest,
                RuntimePin("strata/releases/v2", "installed", remaining, digest),
            ),
        ),
        False,
    )
    path = selection_path(scope.prefix, "not-listed")
    path.parent.mkdir()
    path.write_text(json.dumps(record.record()))

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "predecessor" in review.items[0].detail
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_recorded_by_another_job(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, plan, _, daemon = eligible_build
    other = builds.approve_runtime_build(plan)
    legacy = DockerBuild()
    builds.run_runtime_build(scope, other.identifier, run=legacy.run, capture=legacy.capture)

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert other.identifier in review.items[0].detail
    assert "Another build job" in review.items[0].detail
    assert not daemon.deletions


def test_candidate_cleanup_keeps_unattested_trial_record(eligible_build: EligibleBuild) -> None:
    selection, scope, plan, _, daemon = eligible_build
    trial = plan.source.registry / "strata-trials" / "old-release.json"
    trial.parent.mkdir()
    trial.write_text(json.dumps({"image_id": IMAGE_ID}))

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert "unattested trial records" in review.items[0].detail
    assert trial.is_file()
    assert not daemon.deletions


def test_candidate_cleanup_keeps_image_when_candidate_test_history_is_unreadable(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, job, daemon = eligible_build
    history = scope.job_directory(job.identifier) / CANDIDATE_TEST_JOURNAL
    history.write_text("{}")

    review = review_job_cleanup(scope.prefix, (selection,), "candidate")

    assert not review.approvable
    assert history.is_file()
    assert not daemon.deletions


def test_candidate_cleanup_refuses_confirmation_while_build_writer_holds_lease(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, job, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")

    with (
        file_guard(scope.job_directory(job.identifier) / ".writer.lock", exclusive=True),
        pytest.raises(ValueError, match="review changed"),
    ):
        apply_job_cleanup(preview, confirm_exclusive=True)

    assert not daemon.deletions
    assert pending_job_cleanup(scope.prefix) is None


def test_candidate_cleanup_rechecks_daemon_consumers_under_guards(
    eligible_build: EligibleBuild,
) -> None:
    selection, scope, _, _, daemon = eligible_build
    preview = review_job_cleanup(scope.prefix, (selection,), "candidate")
    daemon.late_container_connection = 3

    blockers = apply_job_cleanup(preview, confirm_exclusive=True)

    assert "container" in blockers[0]
    pending = pending_job_cleanup(scope.prefix)
    assert pending is not None
    assert pending.targets[0].state == "pending"
    assert not daemon.deletions


def test_run_runtime_build_preserves_success_if_creation_receipt_cannot_be_written(
    eligible_build: EligibleBuild,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, scope, plan, _, daemon = eligible_build
    another = builds.approve_runtime_build(plan)
    write = builds._write

    def no_receipt(directory: Path, name: str, contents: bytes) -> None:
        if name == CREATION_RECEIPT:
            raise OSError("Cannot persist candidate receipt")
        write(directory, name, contents)

    monkeypatch.setattr(builds, "_write", no_receipt)
    completed = builds.run_runtime_build(
        scope, another.identifier, run=daemon.run, capture=daemon.capture
    )

    assert completed.state == "succeeded"
    assert not (completed.attempt_directory(scope) / CREATION_RECEIPT).exists()
    selection = CleanupSelection(
        JobKey("build", scope.prefix, scope.checkout, completed.identifier), completed.attempt
    )
    review = review_job_cleanup(scope.prefix, (selection,), "candidate")
    assert not review.approvable
    assert "creation ownership receipt" in review.items[0].detail


def test_job_cleanup_screen_skips_pending_image_when_user_keeps_blocked_candidate(
    eligible_build: EligibleBuild,
) -> None:
    from jobs_tui import JobsScope
    from test_jobs_tui import JobsApp

    selection, scope, _, _, daemon = eligible_build
    review = review_job_cleanup(scope.prefix, (selection,), "candidate")
    daemon.late_container_connection = 3
    assert apply_job_cleanup(review, confirm_exclusive=True)
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            assert await pilot.click("#jobs-history-check-finished")
            assert await pilot.click("#jobs-history-cleanup")
            await app.workers.wait_for_complete()

            assert await pilot.click("#job-cleanup-skip")
            await app.workers.wait_for_complete()

            assert "Skipped" in str(app.screen.query_one("#job-cleanup-status", Static).content)
            assert pending_job_cleanup(scope.prefix) is None
            assert not daemon.deletions

    asyncio.run(scenario())


def test_candidate_cleanup_requires_visible_exclusive_confirmation_in_jobs(
    eligible_build: EligibleBuild,
) -> None:
    from jobs_tui import JobsScope
    from test_jobs_tui import JobsApp

    _, scope, _, _, daemon = eligible_build
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            assert await pilot.click("#jobs-history-check-finished")
            assert await pilot.click("#jobs-history-cleanup")
            await app.workers.wait_for_complete()
            assert await pilot.click("#job-cleanup-candidate")
            await app.workers.wait_for_complete()
            confirmation = app.screen.query_one("#job-cleanup-confirm", Button)
            details = app.screen.query_one("#job-cleanup-details", Static)
            assert "exclusive disposal" in str(confirmation.label)
            assert "manual image ID references" in str(details.content)
            assert not daemon.deletions

            assert await pilot.click("#job-cleanup-confirm")
            await app.workers.wait_for_complete()

            assert len(daemon.deletions) == 1

    asyncio.run(scenario())
