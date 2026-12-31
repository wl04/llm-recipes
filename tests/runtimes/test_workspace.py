import errno
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import radiance, strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.application.preparation import Target
from llm_recipes.application.profiles import Profile
from llm_recipes.application.runtimes.acquisition import Runtime, Strategy
from llm_recipes.application.runtimes.updates import Availability
from llm_recipes.application.runtimes.workspace import (
    Consumer,
    Release,
    RuntimeWorkspace,
    Selection,
)
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from tests.instances.external import IMAGE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, install, preview

RUNTIMES = Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts"


def workspace(app: Launcher) -> RuntimeWorkspace:
    materials = app.materials(app.store.identity())
    runtime = app.runtime(materials)
    images = runtime.native.images

    def project(profile: Profile, release: str) -> Target:
        assert release == profile.draft.release
        return runtime.select(profile.id).target

    def installation(key: str) -> str:
        return images.installation(key, images.docker.access())[1]

    return RuntimeWorkspace(materials, app.profiles(), project, installation, images.observe_build)


def release_row(service: RuntimeWorkspace) -> Release:
    (family,) = service.profiles.catalog.list(Kind.RUNTIME)
    (release,) = service.family(family.id).releases
    return release


def plan(service: RuntimeWorkspace, app: Launcher, choice: Selection) -> Review:
    return service.preview(choice, app.operations(), app.observe(Workspace.RUNTIMES))


def test_build_offers_distinct_starter_when_original_strata_bundle_is_registered(
    tmp_path: Path,
) -> None:
    app = launcher(None, False, authority=tmp_path / "authority", run=External())
    app.store.initialize()
    service = workspace(app)
    source = shutil.copytree(RUNTIMES / "strata", tmp_path / "source")
    recipe = source / "Dockerfile"
    recipe.write_text(
        recipe.read_text().replace(
            "/opt/src/strata-source/terminal/tools/vision", "/opt/src/strata/tools/vision"
        )
    )
    staged = tmp_path / "staged"
    staged.mkdir()
    original = strata.stage(source, staged)
    assert original.sha256 == "fe0fa22683379362fa8d8a8818e9b90199abeea336832ff6ff942b3270a84768"
    review = service.register(
        staged, original.sha256, app.operations(), app.observe(Workspace.RUNTIMES)
    )
    assert app.run_worker(approve(app, review, "original"), 1).state == JobState.SUCCEEDED

    releases = [r for r in service.releases() if r.runtime.family == "strata"]
    (registered,) = (r for r in releases if r.registered)
    (starter,) = (r for r in releases if not r.registered)
    build = preview(app, Request("runtimes.build", starter.id))

    assert registered.runtime.release == starter.runtime.release == "v0.2.33"
    assert registered.id != starter.id
    assert registered.runtime.bundle == original.sha256 != starter.runtime.bundle
    assert not build.blockers
    assert build.steps[0].kind == "register-packaged-bundle"
    assert dict(build.steps[0].inputs)["sha256"] == starter.runtime.bundle
    assert app.run_worker(approve(app, build, "starter"), 1).state == JobState.SUCCEEDED
    assert service.materials.release(registered.id).sha256 == original.sha256
    assert service.materials.release(starter.id).sha256 == starter.runtime.bundle


def test_register_reviews_only_trusted_bundle_before_publication(tmp_path: Path) -> None:
    app = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    app.store.initialize()
    service = workspace(app)
    path = tmp_path / "source"
    path.mkdir()
    bundle = radiance.stage(RUNTIMES / "radiance", path)
    snapshot = app.observe(Workspace.RUNTIMES)
    offered = next(row for row in snapshot.rows if row.label == "radiance")
    assert offered.state == "Available"

    with pytest.raises(Problem) as mismatch:
        service.register(path, "0" * 64, app.operations(), snapshot)
    review = service.register(path, bundle.sha256, app.operations(), snapshot)

    assert mismatch.value.reason == Reason.CHANGED
    assert review == bundle.review(snapshot.store, offline=False)
    with pytest.raises(Problem, match="registration changed"):
        service.guard_register(path / "other", bundle.sha256, review)
    assert not service.profiles.catalog.list(Kind.RUNTIME)
    result = app.run_worker(approve(app, review, "bundle"), 1)
    assert result.state == JobState.SUCCEEDED
    registered = next(row for row in app.observe(Workspace.RUNTIMES).rows if row.key == offered.key)
    assert registered.state == "Registered"
    assert registered.releases == offered.releases
    (family,) = service.profiles.catalog.list(Kind.RUNTIME)
    detail = service.family(family.id)
    assert detail.availability == Availability.PINNED_ONLY
    (release,) = detail.releases
    assert release.runtime == Runtime.from_bundle(bundle)
    assert not release.installations
    assert not release.profiles


@pytest.mark.parametrize(
    ("publication", "state", "progress"),
    [
        ("before", JobState.FAILED, "failed"),
        ("after", JobState.BLOCKED, "succeeded"),
        ("corrupt", JobState.UNCERTAIN, "uncertain"),
    ],
)
def test_reconcile_settles_packaged_registration_from_publication_evidence(
    tmp_path: Path, publication: str, state: JobState, progress: str
) -> None:
    run = External()
    app = launcher(None, False, authority=tmp_path / "authority", run=run)
    store = app.store.initialize()
    materials = app.materials(store)
    ops = app.operations()
    (release,) = workspace(app).family(next(iter(materials.runtime_families()))).releases
    review = ops.preview(Request("runtimes.build", release.id), app.observe(Workspace.RUNTIMES))
    job = approve(app, review, "starter")
    assert app.jobs.claim(job, 1, "interrupted", review.digest)
    assert app.jobs.begin(job, "interrupted", 0)
    if publication != "before":
        assert materials.packaged is not None
        bundle, _ = materials.packaged.publish(release.runtime.family, release.runtime.bundle)
        if publication == "corrupt":
            bundle.source.joinpath("manifest.json").chmod(0o644)
    revision = app.jobs.inspect_job(job).revision

    result = ops.reconcile(job, revision)

    assert result.state == state
    assert result.progress[0].state == progress
    assert not run.effects
    assert not app.profiles().catalog.list(Kind.INSTALLATION)
    if publication == "after":
        assert materials.release(release.id).sha256 == release.runtime.bundle
    else:
        assert not app.profiles().catalog.list(Kind.RELEASE)
    if publication == "before":
        assert not app.store.roots.data.joinpath("bundles").exists()
        assert approve(app, review, "fresh-approval") != job


def test_reconcile_retries_bundle_directory_sync_before_recording_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = launcher(None, False, authority=tmp_path / "authority", run=External())
    store = app.store.initialize()
    materials = app.materials(store)
    ops = app.operations()
    (release,) = workspace(app).family(next(iter(materials.runtime_families()))).releases
    review = ops.preview(Request("runtimes.build", release.id), app.observe(Workspace.RUNTIMES))
    job = approve(app, review, "starter")
    assert app.jobs.claim(job, 1, "interrupted", review.digest)
    assert app.jobs.begin(job, "interrupted", 0)
    assert materials.packaged is not None
    root = app.store.roots.data / "bundles"
    published = root / release.runtime.bundle
    sync = os.fsync

    def fail_publication_sync(fd: int) -> None:
        if published.exists() and os.path.samestat(os.fstat(fd), root.stat()):
            raise OSError(errno.EIO, "Bundle directory sync failed")
        sync(fd)

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", fail_publication_sync)
        with pytest.raises(Problem) as publication:
            materials.packaged.publish(release.runtime.family, release.runtime.bundle)
        assert publication.value.reason == Reason.UNCERTAIN
        assert published.is_dir()
        pending = ops.reconcile(job, app.jobs.inspect_job(job).revision)

    assert pending.state == JobState.UNCERTAIN
    assert not app.profiles().catalog.list(Kind.RELEASE)

    reconciled = ops.reconcile(job, pending.revision)
    assert reconciled.state == JobState.BLOCKED
    assert materials.release(release.id).source == published


def test_preview_uses_native_pinned_build_without_any_models(tmp_path: Path) -> None:
    run = External()
    app = launcher(None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run)
    app.store.initialize()
    release = install(app, tmp_path / "source")
    service = workspace(app)
    row = release_row(service)
    request = Request("runtimes.build", release)

    automatic = plan(service, app, Selection(row))
    explicit = plan(service, app, Selection(row, Strategy.BUILD))
    offline = plan(service, replace(app, offline=True), Selection(row))

    assert automatic == explicit == preview(app, request)
    assert not automatic.blockers
    assert [step.kind for step in automatic.steps] == ["pull-base", "build-image"]
    assert dict(automatic.facts)["transfer_bytes"] is None
    assert offline.blockers
    assert not run.effects
    result = app.run_worker(approve(app, automatic, "build"), 1)
    assert result.state == JobState.SUCCEEDED
    ready = plan(service, app, Selection(row))
    assert not ready.steps
    assert not ready.blockers
    with pytest.raises(Problem) as error:
        plan(service, app, Selection(row, Strategy.PREBUILT))
    assert error.value.reason == Reason.BLOCKED
    assert run.effects == ["pull", "build"]


def test_family_lists_exact_usage_without_probing_missing_models(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    service = workspace(app)
    (family,) = service.profiles.catalog.list(Kind.RUNTIME)
    (tmp_path / "model.gguf").unlink()

    detail = service.family(family.id)
    (row,) = detail.releases
    (comparison,) = service.compare(row)

    assert detail.name == "strata"
    assert detail.availability == Availability.UNAVAILABLE
    assert row.runtime == Runtime.from_bundle(service.materials.release(profile.draft.release))
    assert row.profiles == (Consumer(profile.id, "Local", 1, None),)
    assert comparison.profile == row.profiles[0]
    assert comparison.release_id == row.id
    assert comparison.impact is None
    assert comparison.reason
    assert service.profiles.get(profile.id) == profile


def test_compare_projects_only_explicit_bundle_without_switching_profiles(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    service = workspace(app)
    (family,) = service.profiles.catalog.list(Kind.RUNTIME)
    source = tmp_path / "inaccessible"
    (source / "commands.py").write_text("# synthetic helper\n")
    staged = tmp_path / "alternative"
    staged.mkdir()
    bundle = strata.stage(source, staged)
    review = service.register(
        staged, bundle.sha256, app.operations(), app.observe(Workspace.RUNTIMES)
    )
    assert app.run_worker(approve(app, review, "alternative"), 1).state == JobState.SUCCEEDED
    rows = service.family(family.id).releases
    proposed = next(row for row in rows if row.runtime.bundle == bundle.sha256)
    runtime = app.runtime(service.materials)

    def project(current: Profile, release: str) -> Target:
        assert current == profile
        selected = runtime.select(current.id)
        if release == current.draft.release:
            return selected.target
        assert release == proposed.id
        image = runtime.native.images.target(release, bundle, app.docker.access())
        return replace(selected.target, identity=image.identity, needs=image.needs)

    (comparison,) = replace(service, project=project).compare(proposed)

    assert comparison.profile.id == profile.id
    assert comparison.release_id == profile.draft.release
    assert comparison.impact is not None
    assert comparison.impact.restart
    assert comparison.impact.verification
    assert service.profiles.get(profile.id) == profile
    assert not service.profiles.catalog.list(Kind.INSTALLATION)


def test_preview_binds_each_selected_revision_when_approval_changes(tmp_path: Path) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    service = workspace(app)
    other = service.profiles.create(replace(profile.draft, name="Other", port=5201))
    row = release_row(service)
    by_id = {item.id: item for item in row.profiles}
    choice = Selection(row, Strategy.BUILD, (by_id[profile.id], by_id[other.id]))
    review = plan(service, app, choice)
    request = Request(
        "prepare", profile.id, (("verify:" + profile.id, True), ("verify:" + other.id, True))
    )
    assert review == preview(app, request)
    assert [step.kind for step in review.steps] == [
        "pull-base",
        "build-image",
        "convert",
        "verify",
        "verify",
    ]
    service.profiles.edit(other.id, 1, replace(other.draft, name="Edited"))

    changed = app.operations(spawn=lambda *_: None).approve(review, "verify")

    assert isinstance(changed, Review)
    with pytest.raises(Problem) as error:
        service.guard(choice, changed)
    assert error.value.reason == Reason.CHANGED
    with pytest.raises(Problem) as error:
        plan(service, app, choice)
    assert error.value.reason == Reason.CHANGED
    assert not run.effects


def test_guard_refuses_rebuild_substitution_and_scope_changes_for_verify_only(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    service = workspace(app)
    before = release_row(service)
    rebuild = plan(service, app, Selection(before, profiles=before.profiles))
    build = plan(service, app, Selection(before))
    assert app.run_worker(approve(app, build, "build"), 1).state == JobState.SUCCEEDED
    row = release_row(service)
    (installation,) = row.installations
    assert installation.image == IMAGE
    assert installation.daemon == "daemon-a"
    choice = Selection(row, profiles=row.profiles, installation=installation)

    review = plan(service, app, choice)

    assert [step.kind for step in review.steps] == ["convert", "verify"]
    assert service.profiles.get(profile.id) == profile
    for changed in (
        rebuild,
        build,
        replace(review, store="different"),
        replace(review, steps=review.steps[:-1]),
    ):
        with pytest.raises(Problem) as error:
            service.guard(choice, changed)
        assert error.value.reason == Reason.CHANGED
    for substitute in (
        replace(installation, daemon="other"),
        replace(installation, image="sha256:" + "f" * 64),
        replace(installation, id="other"),
    ):
        altered = replace(
            choice, release=replace(row, installations=(substitute,)), installation=substitute
        )
        with pytest.raises(Problem) as error:
            service.guard(altered, review)
        assert error.value.reason == Reason.CHANGED
    run.bundle = "f" * 64
    with pytest.raises(Problem) as error:
        plan(service, app, choice)
    assert error.value.reason == Reason.CHANGED
    assert run.effects == ["pull", "build"]
