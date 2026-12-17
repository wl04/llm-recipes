import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Progress, Request
from llm_recipes.application.removal import removed
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.docker import Docker, Engine
from llm_recipes.infrastructure.processes import Result
from llm_recipes.infrastructure.removal import files
from llm_recipes.infrastructure.removal._files_manifest import Entry, Store, inventory
from tests.adapters.strata.fixture import gguf
from tests.benchmarks.test_workflow import Child, install, workload
from tests.instances.external import IMAGE, External, Hardware
from tests.instances.test_lifecycle import prepared
from tests.instances.test_runtime import approve, preview
from tests.instances.test_runtime import install as install_runtime
from tests.models.import_fixture import pinned_manifest
from tests.models.test_downloads import Transfer
from tests.removal.test_management import selection


@dataclass
class Boundary(External):
    accessible: bool = True
    invalid_identity: bool = False
    other_daemon: bool = False
    foreign: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    tagged: bool = False
    removed: bool = False
    after_delete: Callable[[], None] | None = None

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        args = argv[5:]
        if self.other_daemon and args[0] == "info":
            return Result(0, "daemon-b 28.1.0")
        if self.invalid_identity and args[0] == "info":
            return Result(0, "invalid")
        if not self.accessible:
            return Result(1, err="unavailable")
        if args[:2] == ("container", "ls") and "--filter" not in args:
            assert "--all" in args
            return Result(0, "\n".join((*self.processes, *self.foreign)))
        if args[:3] == ("container", "inspect", "--format"):
            key = args[-1]
            mounts = self.foreign.get(key)
            if mounts is None:
                mounts = [
                    {"Type": "bind", "Source": str(source)}
                    for source in self.processes[key].mounts.values()
                ]
            return Result(0, json.dumps([key, IMAGE, mounts]))
        if args[:2] == ("image", "inspect") and args[-1] == IMAGE:
            if self.removed:
                return Result(1, err="Error: No such image: missing")
            if "RepoTags" in args[-2]:
                return Result(0, json.dumps([IMAGE, ["unrelated"] if self.tagged else [], []]))
        if args[:2] == ("image", "ls") and "--filter" not in args:
            return Result(0, "" if self.removed else IMAGE)
        if args[:2] == ("image", "rm"):
            assert args == ("image", "rm", "--no-prune", IMAGE)
            self.effects.append("remove-image")
            self.removed = True
            if self.after_delete:
                self.after_delete()
            return Result(0)
        return super().__call__(argv, foreground=foreground)


def application(path: Path, run: Boundary) -> Launcher:
    app = launcher(None, False, authority=path / "authority", host=Hardware(path), run=run)
    app.store.initialize()
    return app


def execute(app: Launcher, value: Request, key: str) -> None:
    result = app.run_worker(approve(app, preview(app, value), key), 1)
    assert result.state == JobState.SUCCEEDED, result.progress


def blob(path: Path, run: Boundary) -> tuple[Launcher, Resource, Path]:
    transfer = Transfer()
    transfer.body = gguf()
    app = launcher(
        None, False, authority=path / "authority", host=Hardware(path), run=run, fetch=transfer
    )
    app.store.initialize()
    source = path / "external.gguf"
    source.write_bytes(transfer.body)
    manifest = path / "model.json"
    pinned_manifest(manifest, {source.name: transfer.body})
    execute(app, Request("models.acquire", str(manifest)), "acquire")
    catalog = app.profiles().catalog
    (artifact,) = catalog.list(Kind.ARTIFACT)
    for kind in (Kind.MODEL, Kind.VARIANT):
        (record,) = catalog.list(kind)
        execute(app, selection("forget", record.id), kind)
    return app, artifact, Path(json.loads(artifact.payload)["path"])


def build(path: Path, run: Boundary) -> tuple[Launcher, Resource]:
    app = application(path, run)
    release = install_runtime(app, path / "source")
    execute(app, Request("runtimes.build", release), "build")
    (record,) = app.profiles().catalog.list(Kind.INSTALLATION)
    return app, record


def test_cleanup_removes_owned_blob_after_clearing_registration_and_history(tmp_path: Path) -> None:
    app, artifact, path = blob(tmp_path, Boundary())
    execute(app, selection("history", *(job.id for job in app.jobs.recent())), "clear")
    request = selection("storage", artifact.id)
    review = preview(app, request)
    assert not review.blockers
    assert dict(review.facts)["reclaimable_bytes"] == len(gguf())
    assert dict(review.steps[0].inputs)["path"] == str(path)

    execute(app, request, "remove")

    assert not path.exists()
    assert (tmp_path / "external.gguf").read_bytes() == gguf()
    assert not app.profiles().catalog.list(Kind.ARTIFACT)


@pytest.mark.parametrize("change", ["path", "bind", "parent", "docker", "marker"])
def test_approval_refuses_new_container_replacement_or_uncertain_access(
    tmp_path: Path, change: str
) -> None:
    run = Boundary()
    app, record, path = blob(tmp_path, run)
    review = preview(app, selection("storage", record.id))
    assert not review.blockers
    if change == "path":
        path.rename(tmp_path / "original")
        path.write_bytes(gguf())
        path.chmod(0o600)
    elif change in ("bind", "parent"):
        source = path if change == "bind" else path.parent
        run.foreign["c" * 64] = [{"Type": "bind", "Source": str(source)}]
    elif change == "docker":
        run.accessible = False
    else:
        os.removexattr(path, "user.llm-recipes.stage")

    changed = app.operations(spawn=lambda *_: None).approve(review, "stale")

    assert isinstance(changed, Review)
    assert changed.blockers
    assert app.jobs.inspect_submission("stale") is None
    assert path.exists()


@pytest.mark.parametrize("phase", ["original", "quarantine", "recovery"])
def test_remove_preserves_bytes_when_container_mounts_during_final_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    run = Boundary()
    app, record, path = blob(tmp_path, run)
    key = approve(app, preview(app, selection("storage", record.id)), "remove")

    def mounted(
        store: Store, name: str, approved: list[Entry] | None = None, *, metadata_only: bool = False
    ) -> list[Entry]:
        live = inventory(store, name, approved, metadata_only=metadata_only)
        original = name == path.name
        if approved and not metadata_only and original == (phase == "original"):
            source = path.parent / name
            run.foreign["c" * 64] = [{"Type": "bind", "Source": str(source)}]
        return live

    def interrupt(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted")

    monkeypatch.setattr(files, "inventory", mounted)

    if phase == "recovery":
        with monkeypatch.context() as interrupted:
            interrupted.setattr(files, "inventory", inventory)
            interrupted.setattr(os, "unlink", interrupt)
            first = app.run_worker(key, 1)
        assert first.state == JobState.UNCERTAIN
        result = app.operations().reconcile(key, first.revision)
    else:
        result = app.run_worker(key, 1)

    assert run.foreign
    assert result.state == (JobState.FAILED if phase == "original" else JobState.UNCERTAIN)
    retained = path if phase == "original" else next(path.parent.glob(".removing-*"))
    assert retained.read_bytes() == gguf()
    assert app.profiles().catalog.get(record.id) == record


def test_remove_preserves_original_when_bind_appears_during_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Boundary()
    app, record, path = blob(tmp_path, run)
    key = approve(app, preview(app, selection("storage", record.id)), "remove")
    guard = Jobs.guard_removal

    def mount(jobs: Jobs, intent: str, step: Step, *, dispatch: bool = False) -> None:
        guard(jobs, intent, step, dispatch=dispatch)
        if dispatch:
            run.foreign["c" * 64] = [{"Type": "bind", "Source": str(path)}]

    monkeypatch.setattr(Jobs, "guard_removal", mount)

    result = app.run_worker(key, 1)

    assert path.read_bytes() == gguf()
    assert result.state == JobState.FAILED
    assert app.profiles().catalog.get(record.id) == record


def test_finish_refuses_to_forget_live_bytes_with_only_an_intent(tmp_path: Path) -> None:
    app, record, path = blob(tmp_path, Boundary())
    review = preview(app, selection("storage", record.id))
    key = approve(app, review, "undispatched")
    assert app.jobs.claim(key, 1, "worker", review.digest)
    intent = app.jobs.begin(key, "worker", 0)
    assert intent

    result = app.jobs.finish(
        key, "worker", intent, Progress("succeeded", outputs=removed(review.steps[0], intent))
    )

    assert result.state == JobState.UNCERTAIN
    assert path.exists()
    assert app.profiles().catalog.get(record.id) == record


def test_reconcile_recovers_quarantined_blob_without_taking_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Boundary()
    app, record, path = blob(tmp_path, run)
    review = preview(app, selection("storage", record.id))
    key = approve(app, review, "remove")
    unlink = os.unlink

    def interrupt(name: str, *, dir_fd: int | None = None) -> None:
        if str(name).startswith(".removing-"):
            raise OSError("interrupted")
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as changes:
        changes.setattr(os, "unlink", interrupt)
        interrupted = app.run_worker(key, 1)
    assert interrupted.state == JobState.UNCERTAIN
    assert not path.exists()
    restarted = launcher(None, False, authority=tmp_path / "authority", run=run)
    run.invalid_identity = True
    lost = restarted.operations().reconcile(key, interrupted.revision)
    assert lost.state == JobState.UNCERTAIN
    run.invalid_identity = False
    path.write_bytes(b"replacement")
    uncertain = restarted.operations().reconcile(key, lost.revision)
    assert uncertain.state == JobState.UNCERTAIN
    assert path.read_bytes() == b"replacement"
    path.rename(tmp_path / "saved")

    final = restarted.operations().reconcile(key, uncertain.revision)

    assert final.state == JobState.SUCCEEDED
    assert not tuple(path.parent.glob(".removing-*"))
    assert not restarted.profiles().catalog.list(Kind.ARTIFACT)


def test_install_reuses_unregistered_bundle_without_claiming_ownership(tmp_path: Path) -> None:
    from llm_recipes.adapters import strata

    app = application(tmp_path, Boundary())
    source = tmp_path / "published"
    source.mkdir()
    bundle = strata.stage(
        Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts/strata", source
    )
    materials = app.materials(app.store.identity())
    materials.bundles.materialize(source, bundle.sha256)

    release = install_runtime(app, tmp_path / "source")

    assert not app.profiles().catalog.get(release).ownership
    assert preview(app, selection("storage", release)).blockers
    installed = materials.bundles.verify(bundle.sha256)
    directory = installed.source
    original = (directory / "manifest.json").read_bytes()

    execute(app, selection("forget", release), "forget-bundle")

    assert not app.profiles().catalog.list(Kind.RELEASE)
    assert (directory / "manifest.json").read_bytes() == original
    assert materials.bundles.verify(bundle.sha256) == installed


def test_remove_requires_bundle_identity_even_with_matching_content(tmp_path: Path) -> None:
    app = application(tmp_path, Boundary())
    release = install_runtime(app, tmp_path / "source")
    record = app.profiles().catalog.get(release)
    assert record.ownership
    request = selection("storage", release)
    review = preview(app, request)
    assert not review.blockers
    path = Path(str(dict(review.steps[0].inputs)["path"]))
    manifest = path / "manifest.json"
    raw = manifest.read_bytes()
    path.chmod(0o755)
    manifest.rename(tmp_path / "old")
    manifest.write_bytes(raw)
    manifest.chmod(0o444)
    path.chmod(0o555)

    assert preview(app, request).blockers
    assert manifest.exists()


def test_remove_refuses_all_container_users_and_foreign_tags_of_owned_image(tmp_path: Path) -> None:
    run = Boundary()
    app, record = build(tmp_path, run)
    request = selection("installation", record.id)
    review = preview(app, request)
    assert not review.blockers
    assert dict(review.facts)["reclaimable_bytes"] is None
    assert dict(review.steps[0].inputs)["image"] == IMAGE
    run.foreign["d" * 64] = []

    assert "d" * 64 in str(preview(app, request).blockers)
    run.foreign.clear()
    run.tagged = True
    assert preview(app, request).blockers
    run.tagged = False
    run.bundle = "c" * 64
    assert preview(app, request).blockers
    assert not run.removed


def test_reconcile_releases_maintenance_when_image_probe_fails_before_dispatch(
    tmp_path: Path,
) -> None:
    run = Boundary()
    app, record = build(tmp_path, run)
    review = preview(app, selection("installation", record.id))
    key = approve(app, review, "remove")
    assert app.jobs.claim(key, 1, "worker", review.digest)
    intent = app.jobs.begin(key, "worker", 0)
    assert intent

    class Interrupted(Docker):
        def require_unused(
            self,
            engine: Engine,
            *,
            path: Path | None = None,
            objects: frozenset[tuple[int, int]] = frozenset(),
            image: str = "",
        ) -> None:
            super().require_unused(engine, path=path, objects=objects, image=image)
            run.accessible = False

    docker = Interrupted(run)

    def dispatch() -> None:
        app.jobs.guard_removal(intent, review.steps[0], dispatch=True)

    with pytest.raises(Problem):
        docker.remove_image(docker.access(), IMAGE, dispatch)
    run.accessible = True
    recovered = app.operations().reconcile(key, app.jobs.inspect_job(key).revision)

    assert not run.removed
    assert recovered.state == JobState.FAILED
    assert app.profiles().catalog.get(record.id) == record
    execute(app, selection("history", key), "unrelated")


@pytest.mark.parametrize("change", ["daemon", "access", "cancel", "tag", "user"])
def test_remove_refuses_image_without_retaining_claim_when_scope_changes_during_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    run = Boundary()
    app, record = build(tmp_path, run)
    key = approve(app, preview(app, selection("installation", record.id)), "remove")
    guard = Jobs.guard_removal

    def change_scope(jobs: Jobs, intent: str, step: Step, *, dispatch: bool = False) -> None:
        guard(jobs, intent, step, dispatch=dispatch)
        if dispatch:
            if change == "cancel":
                jobs.cancel(key, jobs.inspect_job(key).revision)
            run.other_daemon = change in ("daemon", "cancel")
            run.accessible = change != "access"
            run.tagged = change == "tag"
            if change == "user":
                run.foreign["d" * 64] = []

    monkeypatch.setattr(Jobs, "guard_removal", change_scope)

    result = app.run_worker(key, 1)

    assert "remove-image" not in run.effects
    assert result.state == (JobState.CANCELLED if change == "cancel" else JobState.FAILED)
    assert app.profiles().catalog.get(record.id) == record
    execute(app, selection("history", key), "unrelated")


@pytest.mark.parametrize("late", ["cancel", "lost", "ordinary"])
def test_remove_confirms_only_exact_image_without_replay_or_parent_pruning(
    tmp_path: Path, late: str
) -> None:
    run = Boundary()
    app, record = build(tmp_path, run)
    release = dict(record.inputs)["release"]
    assert preview(app, selection("storage", release)).blockers
    review = preview(app, selection("installation", record.id))
    key = approve(app, review, "uninstall")

    def after() -> None:
        if late == "lost":
            raise Problem(Reason.UNAVAILABLE, "Reply lost")
        if late == "cancel":
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)

    run.after_delete = after
    result = app.run_worker(key, 1)
    if late == "lost":
        assert result.state == JobState.UNCERTAIN
        assert app.profiles().catalog.get(record.id) == record
        result = app.operations().reconcile(key, result.revision)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert run.effects.count("remove-image") == 1
    assert run.base
    assert not app.profiles().catalog.list(Kind.INSTALLATION)
    execute(app, selection("storage", release), "bundle")
    assert not app.profiles().catalog.list(Kind.RELEASE)
    assert (tmp_path / "inaccessible" / "manifest.json").is_file()


def test_remove_protects_conversion_until_profile_and_stopped_converter_are_gone(
    tmp_path: Path,
) -> None:
    run = Boundary()
    app, profile = prepared(tmp_path, run)
    (conversion,) = app.profiles().catalog.list(Kind.CONVERSION)
    request = selection("storage", conversion.id)
    assert profile.id in str(preview(app, request).blockers)
    app.profiles().remove(profile.id, profile.revision)
    assert next(iter(run.processes)) in str(preview(app, request).blockers)
    run.processes.clear()

    execute(app, request, "conversion")

    assert not app.profiles().catalog.list(Kind.CONVERSION)
    assert app.profiles().catalog.list(Kind.INSTALLATION)


def test_remove_retires_only_the_exported_private_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Boundary()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, Child())
    execute(app, workload(profile.id, temporary=True), "benchmark")
    reports = app.benchmarks().reports
    (record,) = reports.list()
    target = tmp_path / "export"
    reports.export(record.id, target)

    execute(app, selection("storage", record.id), "report")

    assert (target / "benchmark.json").is_file()
    assert not reports.list()
    assert app.profiles().get(profile.id) == profile
