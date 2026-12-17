from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Workspace
from llm_recipes.infrastructure.processes import Result
from tests.instances.external import IMAGE, External
from tests.instances.test_cli import call
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected


def test_runtimes_list_offers_exact_starters_without_docker_on_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_docker(*args: object, **kwargs: object) -> Result:
        pytest.fail("Discovery must not contact Docker")

    app = bootstrap.launcher(None, False, authority=tmp_path / "authority", run=no_docker)
    app.store.initialize()
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)

    rows = call(tmp_path, "runtimes", "list")["rows"]

    assert {row["label"]: row["releases"][0][1] for row in rows} == {
        "radiance": "v2.10.1",
        "strata": "v0.2.33",
        "tabbyapi": "v1.7.4",
    }
    assert {row["state"] for row in rows} == {"Available"}
    assert not app.store.roots.data.joinpath("bundles").exists()
    assert not app.jobs.recent()


def test_compare_returns_foreground_remedy_without_requesting_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NeedsAccess(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            assert not foreground
            if argv[0] == "/usr/bin/docker":
                return Result(1, err="permission denied")
            if argv == ("/usr/bin/sudo", "-V"):
                return Result(0, "Sudo version 1.9.17p2\n")
            assert argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--")
            return Result(1, err="sudo: a password is required")

    app, profile = selected(tmp_path, NeedsAccess())
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    jobs = app.jobs.recent()

    error = call(tmp_path, "runtimes", "compare", profile.draft.release, status=3)

    assert error["reason"] == "interactive-required"
    assert "foreground" in error["remedy"]
    assert app.profiles().get(profile.id) == profile
    assert app.jobs.recent() == jobs


def test_versions_observe_immutable_installation_and_compare_without_profile_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    row = next(
        row
        for row in app.observe(Workspace.RUNTIMES).rows
        if profile.draft.release in dict(row.releases)
    )
    effects = tuple(run.effects)

    family = call(tmp_path, "runtimes", "versions", row.key)
    comparison = call(tmp_path, "runtimes", "compare", profile.draft.release)

    (release,) = family["releases"]
    assert release["id"] == profile.draft.release
    assert release["installations"][0]["image"] == IMAGE
    (impact,) = comparison["profiles"]
    assert impact["profile"]["id"] == profile.id
    assert not impact["impact"]["restart"]
    assert app.profiles().get(profile.id) == profile
    assert tuple(run.effects) == effects


def test_provision_blocks_prebuilt_and_reviews_selected_tests_on_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    args = ("runtimes", "provision", profile.draft.release)

    denied = call(tmp_path, *args, "--strategy", "prebuilt", status=3)
    reviewed = call(tmp_path, *args, "--strategy", "build", "--verify", profile.id)

    assert denied["reason"] == "blocked"
    assert [step["kind"] for step in reviewed["steps"]] == [
        "pull-base",
        "build-image",
        "convert",
        "verify",
    ]
    assert not run.effects


def test_verify_requires_exact_recorded_installation_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: app)
    args = ("runtimes", "verify", profile.draft.release, "--profile", profile.id, "--installation")
    row = next(
        row
        for row in app.observe(Workspace.RUNTIMES).rows
        if profile.draft.release in dict(row.releases)
    )
    (release,) = app.runtimes().family(row.key).releases
    (installation,) = release.installations
    effects = tuple(run.effects)

    refused = call(tmp_path, *args, "unknown", status=3)
    reviewed = call(tmp_path, *args, installation.id)

    assert refused["reason"] == "changed"
    assert [step["kind"] for step in reviewed["steps"]] == ["verify"]
    assert installation.id in reviewed["steps"][0]["requires"]
    assert tuple(run.effects) == effects
