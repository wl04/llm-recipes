from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.adapters import strata
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Problem, Reason, Step, canonical
from llm_recipes.domain.preparation import Work
from llm_recipes.infrastructure.processes import Result
from tests.instances.external import IMAGE, External, Process
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.instances.test_temporary import verify
from tests.instances.test_verification import API


@dataclass
class EngineHost(External):
    daemon: str = "daemon-a"
    version: str = "28.1.0"
    cached: bool = False
    prune_after_build: bool = False
    base_queries: int = 0

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2\n")
        elevated = argv[0] == "/usr/bin/sudo"
        if elevated:
            argv = argv[4:]
        if argv[5] == "info":
            if self.cached and not elevated:
                return Result(1, err="permission denied")
            return Result(0, f"{self.daemon} {self.version}")
        if argv[5:7] == ("image", "inspect") and "@sha256:" in argv[-1]:
            self.base_queries += 1
        result = super().__call__(argv, foreground=foreground)
        if self.prune_after_build and argv[5] == "build":
            self.base = False
        return result


def test_build_recovers_verified_image_after_access_change_without_new_build(
    tmp_path: Path,
) -> None:
    run = EngineHost(base=True, lose_build=True)
    app, profile = selected(tmp_path, run)
    request = Request("runtimes.build", profile.draft.release)
    key = approve(app, preview(app, request), "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    run.cached = True
    run.version = "28.1.1"

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.SUCCEEDED
    assert run.effects == ["build"]
    assert not preview(app, request).steps


def test_reconcile_recovers_untagged_image_when_original_lookup_missed_it(tmp_path: Path) -> None:
    class HiddenImage(EngineHost):
        hidden = True

        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if self.hidden and argv[5:7] == ("image", "ls"):
                return Result(0)
            return super().__call__(argv, foreground=foreground)

    run = HiddenImage(base=True)
    app, profile = selected(tmp_path, run)
    request = Request("runtimes.build", profile.draft.release)
    key = approve(app, preview(app, request), "untagged")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    assert "No matching image" in pending.progress[-1].detail
    missing = app.operations().reconcile(key, pending.revision)
    assert missing.state == JobState.UNCERTAIN
    assert "No matching image" in missing.progress[-1].detail
    assert "Reconcile in Jobs" not in missing.progress[-1].detail
    run.hidden = False

    result = app.operations().reconcile(key, missing.revision)

    assert result.state == JobState.SUCCEEDED
    assert result.id == key
    assert result.review.digest == pending.review.digest
    assert not preview(app, request).steps
    assert run.effects == ["build"]


@pytest.mark.parametrize("outcome", ["confirmed", "wrong operation", "wrong bundle", "absent"])
def test_reconcile_releases_failed_build_only_with_exact_terminal_evidence(
    tmp_path: Path, outcome: str
) -> None:
    class FailedSolve(EngineHost):
        operation = ""

        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            args = argv[5:]
            if args[0] == "build":
                self.effects.append("build")
                labels = dict(a.split("=", 1) for a in args if a.startswith("llm-recipes."))
                self.operation = labels["llm-recipes.operation"]
                self.bundle = labels["llm-recipes.bundle"]
                return Result(1, err="ERROR: failed to solve: unknown")
            if args[:4] == ("buildx", "--builder", "default", "history"):
                assert Path(argv[2]).parent == Path("/tmp")
                if args[4] == "ls":
                    return Result(0, "" if outcome == "absent" else "record123")
                assert args[4] == "inspect"
                assert args[-1] == "record123"
                operation = "0" * 32 if outcome == "wrong operation" else self.operation
                bundle = "1" * 64 if outcome == "wrong bundle" else self.bundle
                return Result(
                    0,
                    f'operation="{operation}" bundle="{bundle}" error=process "/bin/sh -c private" '
                    "did not complete successfully: exit code: 2",
                )
            return super().__call__(argv, foreground=foreground)

    run = FailedSolve(base=True)
    app, profile = selected(tmp_path, run)
    request = Request("runtimes.build", profile.draft.release)
    key = approve(app, preview(app, request), "old-build")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    assert pending.progress[-1].detail == (
        "BuildKit could not complete the build (exit 1). Reconcile in Jobs."
    )

    checked = app.operations().reconcile(key, pending.revision)

    assert run.effects == ["build"]
    if outcome == "confirmed":
        assert checked.state == JobState.FAILED
        assert checked.progress[-1].detail == "BuildKit command failed (exit 2)"
        assert approve(app, preview(app, request), "new-build") != key
        assert run.effects == ["build"]
    else:
        assert checked.state == JobState.UNCERTAIN
        assert checked.actions == ("reconcile",)


def test_reconcile_preserves_build_diagnostic_when_image_cannot_be_proven(tmp_path: Path) -> None:
    class BrokenBuildx(EngineHost):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:6] == ("build",):
                self.effects.append("build")
                error = "ERROR: mkdir /proc/self/buildx: permission denied\nsecret=xyz"
                return Result(1, err=error)
            return super().__call__(argv, foreground=foreground)

    run = BrokenBuildx(base=True)
    app, profile = selected(tmp_path, run)
    request = Request("runtimes.build", profile.draft.release)
    key = approve(app, preview(app, request), "buildx-error")
    app.run_worker(key, 1)
    pending = app.jobs.inspect_job(key)
    detail = pending.progress[-1].detail
    assert "Buildx cannot write" in detail
    assert "secret" not in detail

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.UNCERTAIN
    assert result.actions == ("reconcile",)
    assert "Buildx cannot write its state (exit 1)" in result.progress[-1].detail
    assert "Last check: No matching image" in result.progress[-1].detail
    assert "Reconcile in Jobs" not in result.progress[-1].detail
    repeated = app.operations().reconcile(key, result.revision)
    assert repeated.progress == result.progress
    assert run.effects == ["build"]


def test_prepare_reuses_installation_offline_when_build_base_is_pruned(tmp_path: Path) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    offline = replace(app, offline=True)
    run.base = False
    run.base_queries = 0

    preparation = preview(offline, Request("prepare", profile.id))
    build = preview(offline, Request("runtimes.build", profile.draft.release))
    launch = preview(offline, Request("instances.start", profile.id))

    assert not preparation.steps
    assert not preparation.blockers
    assert not build.steps
    assert not build.blockers
    assert not launch.blockers
    assert IMAGE in str(launch.steps[0].inputs)
    assert run.base_queries == 0
    assert run.effects == ["pull", "build", "create", "start"]


def test_prepare_refuses_changed_image_labels_when_build_base_is_pruned(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.base = False
    run.bundle = "f" * 64

    with pytest.raises(Problem) as error:
        preview(app, Request("prepare", profile.id))

    assert error.value.reason == Reason.CHANGED


def test_inspect_refuses_historical_base_when_build_recipe_changes(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.base = False
    images = app.runtime(app.materials(app.store.identity())).native.images
    changed = replace(images, describe=lambda b: replace(strata.build(b), recipe="other"))
    target = changed.resolve(Request("runtimes.build", profile.draft.release))
    pull = next(need.producer for need in target.needs if need.role == "base")
    assert pull

    with pytest.raises(Problem) as error:
        changed.inspect(Work(pull, ()))

    assert error.value.reason == Reason.CHANGED


@pytest.mark.parametrize("change", ["version", "route"])
def test_prepare_reuses_verified_outputs_only_on_fresh_review_after_access_change(
    tmp_path: Path, change: str
) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    request = Request("prepare", profile.id)
    previous = preview(app, request)
    if change == "version":
        run.version = "28.1.1"
    else:
        run.cached = True

    current = preview(app, request)
    launch = preview(app, Request("instances.start", profile.id))

    assert current.digest != previous.digest
    assert dict(current.facts)["inputs"] == dict(previous.facts)["inputs"]
    assert not current.steps
    assert not current.blockers
    assert not launch.blockers
    assert IMAGE in str(launch.steps[0].inputs)
    assert run.effects == ["pull", "build", "create", "start"]


def test_prepare_refuses_pending_approval_when_engine_access_changes(tmp_path: Path) -> None:
    run = EngineHost()
    app, profile = selected(tmp_path, run)
    key = approve(app, preview(app, Request("prepare", profile.id)), "prepare")
    run.cached = True

    with pytest.raises(Problem) as error:
        app.run_worker(key, 1)

    assert error.value.reason == Reason.CHANGED
    assert not run.effects


def test_prepare_finishes_temporary_verification_when_base_disappears_after_build(
    tmp_path: Path,
) -> None:
    run = EngineHost(prune_after_build=True)
    app, profile = selected(tmp_path, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api))
    plan = preview(app, verify(profile.id, profile.id))

    job = app.run_worker(approve(app, plan, "verify"), 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert not run.base
    assert run.effects.count("build") == 1
    assert api.requests


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("version_changed", [False, True])
def test_retry_runs_only_failed_conversion_after_pruning_build_base(
    tmp_path: Path, version_changed: bool, offline: bool
) -> None:
    def fail(process: Process) -> None:
        process.exit_code = 1

    run = EngineHost(after=fail)
    app, profile = selected(tmp_path, run)
    request = Request("prepare", profile.id)
    job = app.run_worker(approve(app, preview(app, request), "prepare"), 1)
    assert job.state == JobState.FAILED
    run.after = None
    run.base = False
    app = replace(app, offline=offline)

    if version_changed:
        run.version = "28.1.1"
        with pytest.raises(Problem) as error:
            app.operations().retry_failed(job.id, job.revision)
        assert error.value.reason == Reason.CHANGED
        retry = preview(app, request)
    else:
        retry = app.operations().retry_failed(job.id, job.revision)

    assert [step.kind for step in retry.steps] == ["convert"]
    assert retry.offline is offline
    assert app.run_worker(approve(app, retry, "retry"), 1).state == JobState.SUCCEEDED
    assert run.effects == ["pull", "build", "create", "start", "create", "start"]


@pytest.mark.parametrize("kind", ["pull-base", "build-image", "convert"])
def test_work_identity_binds_exact_scope_and_refuses_invalid_engine_evidence(kind: str) -> None:
    def identity(**changes: str) -> str:
        engine = {
            "daemon": "daemon-a",
            "endpoint": "unix:///var/run/docker.sock",
            "route": "direct",
            "version": "28.1.0",
            **changes,
        }
        return Work(Step(kind, "slot", (("engine", canonical(engine)),)), ()).identity

    producer = identity()

    assert producer != identity(daemon="daemon-b")
    assert producer != identity(endpoint="unix:///run/docker.sock")
    assert producer == identity(version="28.1.1", route="cached")
    for invalid in ({"extra": "unknown"}, {"route": "unknown"}, {"version": ""}):
        with pytest.raises(Problem):
            identity(**invalid)
