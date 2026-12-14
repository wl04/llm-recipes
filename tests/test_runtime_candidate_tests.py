import json
import os
import shutil
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from email.message import Message
from hashlib import sha256 as bytes_sha256
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request
from uuid import uuid4

import comfyui_smoke
import install
import model_smoke
import prepare_comfyui_models
import pytest
import runtime_build_jobs as jobs
import runtime_candidate_tests
import runtime_trial_status
import strata_downloads
import strata_mtp_fetch
import upgrade_runtime
from baseline.api import post_json
from baseline.lifecycle import LifecycleError
from candidate_model_inputs import ComfyCheckpointDownload, Exl3Download, StrataMtpDownload
from doctor import read_json
from exl3_artifacts import (
    check_locked_file,
    conversion_path,
    locked_files,
    prepared_root,
    source_path,
)
from exl3_fixtures import write_conversion
from launcher import Recipe, discover_recipes
from lifecycle_locks import conflicting_flock, file_guard
from model_artifacts import (
    inventory,
    sha256,
    strata_mtp_cache,
    strata_mtp_inputs,
    strata_pack_inputs,
    strata_weight_sources,
)
from model_smoke import run as run_model_smoke
from prepare_comfyui_models import Checkpoint
from recipe_library import read_membership, save_membership
from runtime_build_plan import RuntimeBuildPlan, TrialInstallation
from runtime_candidate_tests import (
    CandidateTestBatch,
    CandidateTestOutcome,
    CandidateTestResult,
    CandidateTestReview,
    approve_candidate_tests,
    review_candidate_test_plan,
    review_candidate_tests,
    run_candidate_tests,
)
from strata_downloads import StrataDownload
from strata_mtp_pin import FETCH_TOOL, MTP_CONVERTERS, TOOLS_DIRECTORY
from test_runtime_trial_cli import (
    EXL3_RECIPE,
    HISTORICAL_STRATA_RECIPE,
    PROJECTOR_BYTES,
    RECIPES,
    InstalledCandidate,
)
from test_runtime_trial_cli import candidate as candidate
from test_runtime_trial_cli import runtime_checkout as runtime_checkout
from test_runtime_trial_status import prohibit_trial_execution as prohibit_trial_execution
from test_runtime_trial_status import snapshot
from test_runtime_trial_status import verified_strata as verified_strata
from test_strata_mtp_source import HASHES, write_source
from test_strata_preparation import prepare
from test_strata_reuse import candidate_tools, save, write_pack
from test_strata_reuse import reuse as reuse
from trial_process import StoppedTrialFailure


@pytest.fixture(autouse=True)
def fake_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_candidate_tests, "refresh_sudo_ticket", lambda: None)


def review(candidate: InstalledCandidate, *recipe_ids: str) -> CandidateTestReview:
    return review_candidate_tests(
        candidate.prefix / "app",
        jobs.BuildScope(candidate.source, candidate.prefix),
        candidate.result.identifier,
        recipe_ids,
        candidate.models,
    )


def mtp_tool(source: StrataMtpDownload, digest: str = "b" * 64) -> str:
    return (
        f"REPO = {source.repository!r}\n"
        f"PINNED_REVISION = {source.revision!r}\n"
        f"SHA256 = {{'mtp.test': {digest!r}}}\n"
    )


def mtp_image_reader(image_id: str | None, tool: str) -> Callable[..., str]:
    def read(*argv: str) -> str:
        assert argv[:5] == ("run", "--rm", "--pull=never", "--network=none", "--entrypoint")
        command, image, *paths = argv[5:]
        assert image == image_id
        if command == "cat":
            assert paths == [FETCH_TOOL]
            return tool
        assert command == "sha256sum"
        assert paths == [str(TOOLS_DIRECTORY / name) for name in MTP_CONVERTERS]
        return "\n".join(
            f"{bytes_sha256(Path(path).name.encode()).hexdigest()}  {path}" for path in paths
        )

    return read


@pytest.fixture(autouse=True)
def read_fixture_mtp_hashes(candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch) -> None:
    def read(*argv: str) -> str:
        lock = read_json(candidate.source / "recipes" / RECIPES[0] / "config/models.lock.json")
        mtp = lock["mtp"]
        source = StrataMtpDownload(
            strata_mtp_cache(candidate.models, mtp["repository"], mtp["revision"]),
            mtp["repository"],
            mtp["revision"],
            "a" * 64,
        )
        return mtp_image_reader(candidate.result.image_id, mtp_tool(source, HASHES["mtp.test"]))(
            *argv
        )

    monkeypatch.setattr(runtime_candidate_tests, "docker_query", read)


def execute_review(
    reviewed: CandidateTestReview, identifier: str | None = None
) -> CandidateTestResult:
    return run_candidate_tests(approve_candidate_tests(reviewed, identifier=identifier))


def supply_local_inputs(candidate: InstalledCandidate) -> None:
    recipes = discover_recipes(candidate.prefix / "app/recipes", local=False)
    for recipe in recipes.values():
        lock = read_json(recipe.directory / "config/models.lock.json")
        for path, spec in strata_weight_sources(
            candidate.models / recipe.data_subpath,
            lock,
            lock.get("projector"),
            use_vision=recipe.vision == "cpu",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as source:
                source.truncate(spec["size_bytes"])
        if recipe.draft == "on":
            mtp = lock["mtp"]
            cache = strata_mtp_cache(candidate.models, mtp["repository"], mtp["revision"])
            if not cache.exists():
                write_source(cache, repository=mtp["repository"], revision=mtp["revision"])


def test_review_candidate_tests_limits_observations_to_explicit_recipes_when_data_is_missing(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    third = candidate.models / "recipes/historical-recipe"
    third.mkdir(parents=True)
    unrelated = candidate.prefix / "app/recipes/unrelated/config/launch.json"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("invalid JSON")
    before = snapshot(candidate.source.parent)

    reviewed = review(candidate, RECIPES[1])

    assert reviewed.data_root == candidate.models
    assert reviewed.attempt is not None
    assert (reviewed.attempt.identifier, reviewed.attempt.attempt, reviewed.attempt.image_id) == (
        candidate.result.identifier,
        candidate.result.attempt,
        candidate.result.image_id,
    )
    assert reviewed.plan_sha256 == candidate.result.plan_sha256
    assert [recipe.recipe_id for recipe in reviewed.recipes] == [RECIPES[1]]
    required = reviewed.recipes[0].prerequisites
    assert any(item.action == "fetch" and item.size_bytes for item in required)
    assert any(
        item.action == "fetch" and item.path is not None and "/mtp/" in str(item.path)
        for item in required
    )
    assert snapshot(candidate.source.parent) == before


@pytest.mark.parametrize(
    "recipe_ids", [(), (RECIPES[0], RECIPES[0]), ("../other",), ("unpublished",)]
)
def test_review_candidate_tests_rejects_noncanonical_scope_when_recipe_ids_are_invalid(
    candidate: InstalledCandidate, recipe_ids: tuple[str, ...]
) -> None:
    with pytest.raises(ValueError, match=r"canonical recipe|lowercase letters"):
        review(candidate, *recipe_ids)


def test_run_candidate_tests_leaves_every_recipe_unrun_when_download_is_interrupted(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, *RECIPES)

    def interrupted_download(*_args: object, **_kwargs: object) -> None:
        raise OSError("connection lost")

    source = next(item for item in reviewed.downloads if isinstance(item, StrataMtpDownload))
    monkeypatch.setattr(
        runtime_candidate_tests,
        "docker_query",
        mtp_image_reader(candidate.result.image_id, mtp_tool(source)),
    )
    monkeypatch.setattr(runtime_candidate_tests, "fetch_strata_source", interrupted_download)

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun", "unrun"]
    assert "download" in (result.stopped or "").lower()
    assert candidate.states() == {}
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("candidate", ["strata-tiny"], indirect=True)
def test_run_candidate_tests_checks_local_strata_hashes_before_any_fetch(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, *RECIPES)
    source = next(item for item in reviewed.downloads if isinstance(item, StrataDownload))
    mtp = next(item for item in reviewed.downloads if isinstance(item, StrataMtpDownload))
    source.path.parent.mkdir(parents=True)
    with source.path.open("wb") as bad_shard:
        bad_shard.truncate(source.size_bytes)
    monkeypatch.setattr(
        runtime_candidate_tests,
        "docker_query",
        mtp_image_reader(candidate.result.image_id, mtp_tool(mtp)),
    )
    monkeypatch.setattr(
        runtime_candidate_tests, "fetch_strata_source", lambda *_args, **_kw: pytest.fail("fetch")
    )

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun", "unrun"]
    assert "approved download" in (result.stopped or "").lower()
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("candidate", ["strata-tiny"], indirect=True)
def test_run_candidate_tests_checks_prepared_projector_hash_before_any_fetch(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", name=RECIPES[0], local=False)[
        RECIPES[0]
    ]
    lock = read_json(recipe.directory / "config/models.lock.json")
    path = candidate.models / recipe.data_subpath / "prepared" / lock["projector"]["path"]
    save(path, PROJECTOR_BYTES)
    reviewed = review(candidate, *RECIPES)
    path.write_bytes(b"\0" * len(PROJECTOR_BYTES))
    monkeypatch.setattr(
        runtime_candidate_tests, "_repair_source", lambda *_: pytest.fail("unexpected download")
    )

    result = execute_review(reviewed)

    assert result.stopped is not None
    assert all(outcome.status == "unrun" for outcome in result.outcomes)
    candidate.verification.assert_not_called()


def test_run_candidate_tests_runs_in_review_order_under_trial_guards_when_each_verifier_succeeds(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    guard = candidate.source / ".git/strata-upgrade.lock"

    def verify(recipe: Recipe, models: Path, image: str, logs: Path) -> None:
        assert conflicting_flock({guard: True}) == guard
        assert models == candidate.models
        assert image == candidate.result.image_id

    candidate.verification.side_effect = verify
    reviewed = review(candidate, *reversed(RECIPES))

    result = execute_review(reviewed)

    assert [(item.recipe_id, item.status) for item in result.outcomes] == [
        (RECIPES[1], "passed"),
        (RECIPES[0], "passed"),
    ]
    assert [call.args[0].name for call in candidate.verification.call_args_list] == list(
        reversed(RECIPES)
    )
    assert set(candidate.states()) == set(RECIPES)
    assert {state["image_id"] for state in candidate.states().values()} == {
        candidate.result.image_id
    }


@pytest.mark.parametrize("candidate", ["comfyui-tiny"], indirect=True)
def test_run_candidate_tests_resumes_saved_target_when_gpu_becomes_idle(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, "comfyui")
    (source,) = reviewed.downloads
    assert isinstance(source, ComfyCheckpointDownload)
    save(source.path, source.checkpoint.filename.encode())
    check = Mock(side_effect=[ValueError("busy GPU"), None])
    monkeypatch.setattr(comfyui_smoke, "check_gpu_idle", check)

    result = execute_review(reviewed)
    batch = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )

    assert "preflight" in (result.stopped or "").lower()
    assert batch.pending == ("comfyui",)
    assert batch.outcomes == (CandidateTestOutcome("comfyui", "unrun"),)
    assert not runtime_candidate_tests.candidate_recovery_pending(batch)
    assert run_candidate_tests(batch).outcomes == (CandidateTestOutcome("comfyui", "passed"),)
    assert check.call_count == 2


@pytest.mark.parametrize("refusal", ["preflight", "start"])
def test_run_candidate_tests_releases_root_only_when_model_launch_was_never_attempted(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    supply_local_inputs(candidate)
    control = Mock()
    getattr(control, refusal).side_effect = LifecycleError("instance running")
    monkeypatch.setattr(model_smoke, "ContainerControl", Mock(return_value=control))
    monkeypatch.setattr(model_smoke, "maintain_sudo_ticket", lambda _: nullcontext())
    candidate.verification.side_effect = run_model_smoke
    reviewed = review(candidate, *RECIPES)

    execute_review(reviewed)
    batch = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )

    assert batch.pending == RECIPES
    assert runtime_candidate_tests.candidate_recovery_pending(batch) == (refusal == "start")
    candidate.verification.assert_called_once()
    if refusal == "preflight":
        control.start.assert_not_called()
        candidate.verification.side_effect = None
        assert [item.status for item in run_candidate_tests(batch).outcomes] == ["passed", "passed"]
    else:
        control.start.assert_called_once()
        with pytest.raises(ValueError, match="Reconcile"):
            runtime_candidate_tests.reconcile_candidate_tests(batch)


def test_run_candidate_tests_stops_later_recipes_when_cleanup_is_unconfirmed_after_failure(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    candidate.verification.side_effect = ValueError("cannot confirm GPU container was retired")
    reviewed = review(candidate, *RECIPES)

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["running", "unrun"]
    assert "cannot confirm" in (result.outcomes[0].detail or "")
    assert "Reconcile the trial" in (result.stopped or "")
    assert list(candidate.states()) == [RECIPES[0]]
    candidate.verification.assert_called_once()


def test_run_candidate_tests_declines_changed_attempt_when_verified_result_was_reviewed(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, *RECIPES)
    approved = approve_candidate_tests(reviewed)
    scope = reviewed.scope
    changed = replace(candidate.result, attempt=uuid4().hex)
    jobs._save_job(scope.job_directory(changed.identifier), changed)

    result = run_candidate_tests(approved)

    assert [item.status for item in result.outcomes] == ["unrun", "unrun"]
    assert "attempt" in (result.stopped or "").lower()
    assert candidate.states() == {}


def test_run_candidate_tests_binds_plan_review_to_matching_success_when_build_finishes(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, _ = jobs.read_successful_runtime_build(scope, candidate.result.identifier)
    reviewed = review_candidate_test_plan(plan, (RECIPES[0],), candidate.models)

    result = execute_review(reviewed, identifier=candidate.result.identifier)

    assert reviewed.attempt is None
    assert result.attempt is not None
    assert result.attempt.attempt == candidate.result.attempt
    assert [(item.recipe_id, item.status) for item in result.outcomes] == [(RECIPES[0], "passed")]
    saved = runtime_candidate_tests.read_candidate_tests(scope, candidate.result.identifier)
    assert any(RECIPES[0] in line for line in saved.progress)
    assert saved.progress[-1].endswith("passed")


def test_run_candidate_tests_leaves_scope_unrun_when_family_guard_is_held(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, *RECIPES)

    with file_guard(candidate.source / ".git/strata-upgrade.lock", exclusive=True):
        result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun", "unrun"]
    assert candidate.states() == {}


def test_run_candidate_tests_rechecks_remaining_inputs_when_an_earlier_recipe_finishes(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, *RECIPES)
    path = next(
        item.path
        for item in reviewed.recipes[1].prerequisites
        if item.action == "local" and item.path and item.path.suffix == ".gguf"
    )

    def verify(*args: object) -> None:
        path.unlink()

    candidate.verification.side_effect = verify

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["passed", "unrun"]
    assert "review" in (result.stopped or "").lower()
    candidate.verification.assert_called_once()

    previous = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )
    revised = replacement_review(previous, RECIPES[1])
    assert path in {source.path for source in revised.downloads}
    approved = approve_candidate_tests(revised)
    assert approved.pending == (RECIPES[1],)
    assert approved.outcomes == result.outcomes
    assert approved.generation != previous.generation


def test_run_candidate_tests_blocks_full_set_preparation_when_strata_drafting_is_disabled(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    manifest = candidate.source / "recipes" / RECIPES[0] / "config/launch.json"
    launch = read_json(manifest)
    launch["draft"] = "off"
    manifest.write_text(json.dumps(launch))
    subprocess.run(
        ["git", "-C", str(candidate.source), "commit", "-qam", "disable draft"], check=True
    )
    assert (
        install.install(candidate.source, candidate.prefix, force=True, with_dependencies=False)
        == 0
    )
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun"]
    assert "Local prerequisites block verification" in (result.stopped or "")
    assert all("MTP" not in item.summary for item in reviewed.recipes[0].prerequisites)
    assert not any(isinstance(source, StrataMtpDownload) for source in reviewed.downloads)
    assert candidate.states() == {}


def test_run_candidate_tests_declines_replaced_data_root_when_path_stays_the_same(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])
    approved = approve_candidate_tests(reviewed)
    candidate.models.rename(candidate.models.with_name("old data root"))
    candidate.models.mkdir()

    result = run_candidate_tests(approved)

    assert [item.status for item in result.outcomes] == ["unrun"]
    assert "data directory" in (result.stopped or "")
    assert candidate.states() == {}


def test_run_candidate_tests_declines_unbuilt_job_when_only_the_plan_was_reviewed(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    supply_local_inputs(candidate)
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, _ = jobs.read_successful_runtime_build(scope, candidate.result.identifier)
    reviewed = review_candidate_test_plan(plan, (RECIPES[0],), candidate.models)
    unbuilt = jobs.approve_runtime_build(plan)

    result = execute_review(reviewed, identifier=unbuilt.identifier)

    assert [item.status for item in result.outcomes] == ["unrun"]
    assert "build attempt" in (result.stopped or "")
    assert result.attempt is None
    assert candidate.states() == {}


def test_run_candidate_tests_declines_replaced_data_root_during_image_inspection(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])
    inspect = jobs.inspect_runtime_build_result

    def replace_root(
        scope: jobs.BuildScope,
        identifier: str,
        *,
        for_trial: bool,
        verification: TrialInstallation | None,
    ) -> tuple[RuntimeBuildPlan, jobs.BuildJob]:
        inspected = inspect(scope, identifier, for_trial=for_trial, verification=verification)
        candidate.models.rename(candidate.models.with_name("old data root"))
        candidate.models.mkdir()
        supply_local_inputs(candidate)
        return inspected

    monkeypatch.setattr(runtime_candidate_tests, "inspect_runtime_build_result", replace_root)

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun"]
    assert "data directory" in (result.stopped or "")
    assert candidate.states() == {}
    candidate.verification.assert_not_called()


def test_candidate_test_batch_persists_approval_and_results_when_reopened(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, _ = jobs.read_successful_runtime_build(scope, candidate.result.identifier)
    reviewed = review_candidate_test_plan(plan, RECIPES, candidate.models)
    candidate.verification.side_effect = None

    approved = runtime_candidate_tests.approve_candidate_tests(
        reviewed, identifier=candidate.result.identifier
    )
    reopened = runtime_candidate_tests.read_candidate_tests(scope, approved.identifier)
    result = run_candidate_tests(reopened)
    finished = runtime_candidate_tests.read_candidate_tests(scope, approved.identifier)

    assert reopened == approved
    assert finished.attempt is not None
    assert finished.attempt.image_id == candidate.result.image_id
    assert finished.outcomes == result.outcomes
    assert [item.status for item in finished.outcomes] == ["passed", "passed"]


def replacement_review(previous: CandidateTestBatch, *recipes: str) -> CandidateTestReview:
    scope = previous.review.scope
    return review_candidate_tests(
        scope.prefix / "app",
        scope,
        previous.identifier,
        recipes,
        previous.review.data_root,
        replace_batch=previous,
    )


def reinstall_launcher(candidate: InstalledCandidate) -> None:
    subprocess.run(
        ["git", "-C", str(candidate.source), "commit", "--allow-empty", "-qm", "refresh launcher"],
        check=True,
    )
    assert (
        install.install(candidate.source, candidate.prefix, force=True, with_dependencies=False)
        == 0
    )


def test_approve_candidate_tests_replaces_unrun_batch_when_launcher_is_reinstalled(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, RECIPES[0])
    repair = Mock(side_effect=OSError("fetch"))
    monkeypatch.setattr(runtime_candidate_tests, "_repair_source", repair)
    result = execute_review(reviewed)
    assert result.outcomes == (CandidateTestOutcome(RECIPES[0], "unrun"),)
    assert "approved download could not be completed" in (result.stopped or "")
    repair.assert_called_once()
    prior = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )
    reinstall_launcher(candidate)
    supply_local_inputs(candidate)

    revised = replacement_review(prior, RECIPES[0])
    assert runtime_candidate_tests.read_candidate_tests(reviewed.scope, prior.identifier) == prior
    approved = approve_candidate_tests(revised)

    assert approved.review.installation.commit != prior.review.installation.commit
    assert approved.generation != prior.generation
    assert prior.attempt is not None
    assert approved.attempt == prior.attempt
    assert approved.pending == prior.pending
    directory = reviewed.scope.job_directory(prior.identifier)
    archive = read_json(directory / f"candidate-tests-{prior.generation}.json")
    assert archive["generation"] == prior.generation
    assert archive["outcomes"][0]["status"] == "unrun"

    result = run_candidate_tests(approved)

    assert result.outcomes == (CandidateTestOutcome(RECIPES[0], "passed"),)
    candidate.verification.assert_called_once()
    _, data_root, image_id, _ = candidate.verification.call_args.args
    assert data_root == prior.review.data_root
    assert image_id == prior.attempt.image_id
    attachment = candidate.states()[RECIPES[0]]["build_attachment"]
    assert isinstance(attachment, dict)
    assert attachment["installation"] == approved.review.installation.stamp


@pytest.mark.parametrize("failed", [False, True])
def test_review_candidate_tests_preserves_completed_outcomes_when_launcher_is_reinstalled(
    candidate: InstalledCandidate, failed: bool
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])
    if failed:
        candidate.verification.side_effect = StoppedTrialFailure("failed")
    result = execute_review(reviewed)
    assert [item.status for item in result.outcomes] == ["failed" if failed else "passed"]
    prior = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )
    reinstall_launcher(candidate)

    with pytest.raises(ValueError, match="leave the approved results intact"):
        replacement_review(prior, RECIPES[1])

    assert runtime_candidate_tests.read_candidate_tests(reviewed.scope, prior.identifier) == prior


def test_approve_candidate_tests_keeps_evidence_when_another_recipe_is_selected(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])
    execute_review(reviewed)
    prior = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )
    evidence = candidate.states()[RECIPES[0]]
    revised = replacement_review(prior, RECIPES[1])
    candidate.verification.side_effect = StoppedTrialFailure("failed")

    approved = approve_candidate_tests(revised)
    result = run_candidate_tests(approved)

    assert approved.pending == (RECIPES[1],)
    assert result.attempt == prior.attempt
    assert [item.status for item in result.outcomes] == ["passed", "failed"]
    assert candidate.states()[RECIPES[0]] == evidence
    directory = reviewed.scope.job_directory(prior.identifier)
    archive = read_json(directory / f"candidate-tests-{prior.generation}.json")
    assert archive["outcomes"][0]["status"] == "passed"
    finished = runtime_candidate_tests.read_candidate_tests(reviewed.scope, prior.identifier)
    retry = runtime_candidate_tests.review_candidate_test_retry(finished)
    assert [recipe.recipe_id for recipe in retry.recipes] == [RECIPES[1]]
    with pytest.raises(ValueError, match="stale"):
        approve_candidate_tests(revised)


def test_approve_candidate_tests_refuses_stale_revision_when_pending_targets_finish(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    prior = approve_candidate_tests(review(candidate, RECIPES[0]))
    revised = replacement_review(prior, RECIPES[1])
    run_candidate_tests(prior)

    with pytest.raises(ValueError, match="stale"):
        approve_candidate_tests(revised)
    finished = runtime_candidate_tests.read_candidate_tests(prior.review.scope, prior.identifier)
    assert finished.outcomes == (CandidateTestOutcome(RECIPES[0], "passed"),)


@pytest.mark.parametrize("launcher_reinstalled", [False, True])
def test_review_candidate_tests_blocks_revision_when_stop_is_uncertain(
    candidate: InstalledCandidate,
    launcher_reinstalled: bool,
) -> None:
    supply_local_inputs(candidate)
    prior = approve_candidate_tests(review(candidate, RECIPES[0]))
    candidate.verification.side_effect = ValueError("unknown")
    run_candidate_tests(prior)
    running = runtime_candidate_tests.read_candidate_tests(prior.review.scope, prior.identifier)
    if launcher_reinstalled:
        reinstall_launcher(candidate)

    with pytest.raises(ValueError, match=r"[Rr]econcile"):
        replacement_review(running, RECIPES[1])


@pytest.mark.parametrize("section", ["recipes", "outcomes"])
@pytest.mark.parametrize("invalid", [[], {}, "../invalid"])
def test_read_candidate_tests_reports_invalid_journal_when_recipe_id_is_not_canonical(
    candidate: InstalledCandidate, section: str, invalid: object
) -> None:
    batch = approve_candidate_tests(review(candidate, RECIPES[0]))
    journal = batch.review.scope.job_directory(batch.identifier) / "candidate-tests.json"
    record = read_json(journal)
    target = record["review"] if section == "recipes" else record
    target[section][0]["recipe_id"] = invalid
    journal.write_text(json.dumps(record))

    with pytest.raises(ValueError, match="Invalid candidate test journal"):
        runtime_candidate_tests.read_candidate_tests(batch.review.scope, batch.identifier)


@pytest.mark.parametrize(
    ("status", "pending", "reconcile"),
    [
        ("passed", True, False),
        ("unrun", False, False),
        ("running", False, True),
        ("failed", True, False),
    ],
)
def test_read_candidate_tests_rejects_outcome_when_inconsistent_with_pending_targets(
    candidate: InstalledCandidate, status: str, pending: bool, reconcile: bool
) -> None:
    batch = approve_candidate_tests(review(candidate, RECIPES[0]))
    journal = batch.review.scope.job_directory(batch.identifier) / "candidate-tests.json"
    record = read_json(journal)
    record["outcomes"][0]["status"] = status
    record["pending"] = [RECIPES[0]] if pending else []
    record["reconcile_required"] = reconcile
    journal.write_text(json.dumps(record))

    with pytest.raises(ValueError, match="Invalid candidate test journal"):
        runtime_candidate_tests.read_candidate_tests(batch.review.scope, batch.identifier)


def test_check_model_smoke_evidence_ignores_malformed_manifest_outside_trial(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    execute_review(review(candidate, RECIPES[0]))
    state = candidate.states()[RECIPES[0]]
    unrelated = Path(str(state["candidate"])) / "recipes" / RECIPES[1] / "config/launch.json"
    unrelated.write_text("invalid JSON")

    upgrade_runtime.check_model_smoke_evidence("trial", state, str(candidate.result.image_id))


def test_run_candidate_tests_keeps_the_approved_one_off_target_when_library_changes(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    initial_membership = (RECIPES[0],)
    save_membership(candidate.prefix, initial_membership, expected=None)
    reviewed = review(candidate, *RECIPES)
    approved = approve_candidate_tests(reviewed, identifier=candidate.result.identifier)
    candidate.verification.side_effect = None

    changed_membership = (HISTORICAL_STRATA_RECIPE,)
    save_membership(candidate.prefix, changed_membership, expected=initial_membership)
    saved = runtime_candidate_tests.read_candidate_tests(reviewed.scope, approved.identifier)
    result = run_candidate_tests(saved)

    assert [(item.recipe_id, item.status) for item in result.outcomes] == [
        (RECIPES[0], "passed"),
        (RECIPES[1], "passed"),
    ]
    assert [call.args[0].name for call in candidate.verification.call_args_list] == list(RECIPES)
    assert read_membership(candidate.prefix) == changed_membership


def test_candidate_test_batch_retries_failed_recipe_only_when_isolate_stopped(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, *RECIPES)
    approved = runtime_candidate_tests.approve_candidate_tests(reviewed)
    candidate.verification.side_effect = [StoppedTrialFailure("generation failed"), None]

    result = run_candidate_tests(approved)
    finished = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )
    retry = runtime_candidate_tests.review_candidate_test_retry(finished)
    candidate.verification.side_effect = None
    retried = run_candidate_tests(runtime_candidate_tests.approve_candidate_tests(retry))

    assert [item.status for item in result.outcomes] == ["failed", "passed"]
    assert [target.recipe_id for target in retry.recipes] == [RECIPES[0]]
    assert [item.status for item in retried.outcomes] == ["passed", "passed"]
    assert [call.args[0].name for call in candidate.verification.call_args_list] == [
        RECIPES[0],
        RECIPES[1],
        RECIPES[0],
    ]
    assert result.attempt == retried.attempt


@pytest.mark.parametrize("candidate", ["strata-tiny"], indirect=True)
def test_run_candidate_tests_fetches_shared_projector_source_once_for_approved_targets(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipes = discover_recipes(candidate.prefix / "app/recipes", local=False)
    projector_source = None
    for name in RECIPES:
        recipe = recipes[name]
        lock = read_json(recipe.directory / "config/models.lock.json")
        projector = lock["projector"]
        for path, spec in strata_weight_sources(
            candidate.models / recipe.data_subpath, lock, projector, use_vision=True
        ):
            if spec["path"] == projector["source"]:
                projector_source = path, spec
            else:
                save(path, spec["path"].encode())
        mtp = lock["mtp"]
        cache = strata_mtp_cache(candidate.models, mtp["repository"], mtp["revision"])
        if not cache.exists():
            write_source(cache, repository=mtp["repository"], revision=mtp["revision"])
    assert projector_source is not None
    path, spec = projector_source
    assert not path.exists()
    reviewed = review(candidate, *RECIPES)
    mtp_pin = next(
        item.download
        for target in reviewed.recipes
        for item in target.prerequisites
        if isinstance(item.download, StrataMtpDownload)
    )
    monkeypatch.setattr(
        runtime_candidate_tests,
        "docker_query",
        mtp_image_reader(candidate.result.image_id, mtp_tool(mtp_pin, HASHES["mtp.test"])),
    )
    candidate.verification.side_effect = None
    fetched: list[StrataDownload] = []

    def fetch(models: Path, source: StrataDownload, *, identity: tuple[int, int]) -> None:
        assert models == candidate.models
        assert identity == reviewed.data_root_identity
        fetched.append(source)
        save(source.path, source.filename.encode())

    monkeypatch.setattr(runtime_candidate_tests, "fetch_strata_source", fetch)

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["passed", "passed"]
    assert [(source.path, source.sha256) for source in fetched] == [(path, spec["sha256"])]


@pytest.mark.parametrize("candidate", ["checkout-only"], indirect=True)
def test_run_candidate_tests_accepts_installed_handoff_when_build_preceded_installation(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    reviewed = review(candidate, RECIPES[0])

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["passed"]


def test_run_candidate_tests_preserves_reconciliation_marker_when_outcome_write_fails(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    from private_records import replace_private_record

    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    failed = False

    def fail_outcome_once(directory: int, name: str, content: bytes) -> None:
        nonlocal failed
        if (
            name == "candidate-tests.json"
            and not failed
            and json.loads(content)["outcomes"][0]["status"] == "passed"
        ):
            failed = True
            raise OSError("outcome write failed")
        replace_private_record(directory, name, content)

    monkeypatch.setattr(runtime_candidate_tests, "replace_private_record", fail_outcome_once)

    result = run_candidate_tests(approved)
    reopened = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )

    assert "outcome write failed" not in (result.stopped or "")
    assert [item.status for item in reopened.outcomes] == ["running"]
    assert reopened.reconcile_required
    assert "Reconcile" in (run_candidate_tests(reopened).stopped or "")
    candidate.verification.assert_called_once()


@pytest.mark.parametrize("proof_matches", [True, False])
def test_reconcile_candidate_tests_requires_exact_proof_after_outcome_write_failure(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, proof_matches: bool
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, *RECIPES))
    record_outcome = runtime_candidate_tests._record_outcome

    def fail_pass_once(
        batch: CandidateTestBatch,
        outcome: CandidateTestOutcome,
        *,
        reconcile_required: bool = False,
    ) -> CandidateTestBatch:
        if outcome.status == "passed":
            raise OSError("cannot publish result")
        return record_outcome(batch, outcome, reconcile_required=reconcile_required)

    with monkeypatch.context() as patch:
        patch.setattr(runtime_candidate_tests, "_record_outcome", fail_pass_once)
        run_candidate_tests(approved)
    interrupted = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )

    if not proof_matches:
        proof_path = candidate.models / ".candidate-test-execution.json"
        proof = read_json(proof_path)
        proof["execution"]["generation"] = uuid4().hex
        proof_path.write_text(json.dumps(proof))
        with pytest.raises(ValueError, match="Reconcile the trial"):
            runtime_candidate_tests.reconcile_candidate_tests(interrupted)
        assert interrupted == runtime_candidate_tests.read_candidate_tests(
            approved.review.scope, approved.identifier
        )
        candidate.verification.assert_called_once()
        return

    reconciled = runtime_candidate_tests.reconcile_candidate_tests(interrupted)

    assert not reconciled.reconcile_required
    assert [item.status for item in reconciled.outcomes] == ["passed", "unrun"]
    assert reconciled.pending == (RECIPES[1],)
    candidate.verification.assert_called_once()


@pytest.mark.parametrize(
    ("after_write", "launcher_reinstalled"), [(False, False), (True, False), (False, True)]
)
def test_reconcile_candidate_tests_restores_unrun_intent_when_launch_never_began(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    after_write: bool,
    launcher_reinstalled: bool,
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, *RECIPES))
    record_outcome = runtime_candidate_tests._record_outcome

    def fail_running_write(
        batch: CandidateTestBatch,
        outcome: CandidateTestOutcome,
        *,
        reconcile_required: bool = False,
    ) -> CandidateTestBatch:
        if outcome.status == "running":
            if after_write:
                record_outcome(batch, outcome, reconcile_required=reconcile_required)
            raise OSError("running intent write interrupted")
        return record_outcome(batch, outcome, reconcile_required=reconcile_required)

    with monkeypatch.context() as patch:
        patch.setattr(runtime_candidate_tests, "_record_outcome", fail_running_write)
        run_candidate_tests(approved)
    interrupted = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )

    assert runtime_candidate_tests.candidate_recovery_pending(interrupted)
    if launcher_reinstalled:
        assert all(item.status == "unrun" for item in interrupted.outcomes)
        reinstall_launcher(candidate)
        with pytest.raises(ValueError, match=r"[Rr]econcile"):
            replacement_review(interrupted, *RECIPES)
    reconciled = runtime_candidate_tests.reconcile_candidate_tests(interrupted)

    assert not reconciled.reconcile_required
    assert not runtime_candidate_tests.candidate_recovery_pending(reconciled)
    assert reconciled.pending == RECIPES
    assert [item.status for item in reconciled.outcomes] == ["unrun", "unrun"]
    assert not (candidate.models / ".candidate-test-execution.json").exists()
    candidate.verification.assert_not_called()
    if launcher_reinstalled:
        revised = replacement_review(reconciled, *RECIPES)
        assert revised.installation != reconciled.review.installation


def test_approve_candidate_retry_preserves_generation_until_old_proof_is_retired(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    candidate.verification.side_effect = StoppedTrialFailure("verified failure")
    unlink = os.unlink

    def fail_retirement(path: str, *, dir_fd: int | None = None) -> None:
        if path == ".candidate-test-execution.json":
            raise OSError("cannot retire the execution proof")
        unlink(path, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", fail_retirement)
        run_candidate_tests(approved)
    batch = runtime_candidate_tests.read_candidate_tests(approved.review.scope, approved.identifier)
    retry = runtime_candidate_tests.review_candidate_test_retry(batch)
    assert runtime_candidate_tests.candidate_recovery_pending(batch)

    with pytest.raises(ValueError, match="Reconcile"):
        approve_candidate_tests(retry)

    unchanged = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )
    assert unchanged == batch
    reconciled = runtime_candidate_tests.reconcile_candidate_tests(batch)
    assert not runtime_candidate_tests.candidate_recovery_pending(reconciled)
    retry_batch = approve_candidate_tests(retry)
    assert retry_batch.pending == (RECIPES[0],)
    assert retry_batch.generation != batch.generation
    candidate.verification.assert_called_once()


def test_reconcile_candidate_restores_prelaunch_evidence_when_running_rename_is_not_synced(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    proof = candidate.models / ".candidate-test-execution.json"
    root = candidate.models.stat()
    fsync = os.fsync
    interrupted_sync = False

    def fail_running_sync(descriptor: int) -> None:
        nonlocal interrupted_sync
        if (
            not interrupted_sync
            and os.path.samestat(os.fstat(descriptor), root)
            and proof.exists()
            and read_json(proof)["state"] == "running"
        ):
            interrupted_sync = True
            raise OSError("root directory sync interrupted after running rename")
        fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_running_sync)
        run_candidate_tests(approved)
    batch = runtime_candidate_tests.read_candidate_tests(approved.review.scope, approved.identifier)
    assert interrupted_sync
    candidate.verification.assert_not_called()

    recovered = runtime_candidate_tests.reconcile_candidate_tests(batch)

    assert not proof.exists()
    assert [item.status for item in recovered.outcomes] == ["unrun"]
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("previously_ran", [False, True])
def test_reconcile_candidate_keeps_root_proof_until_replayed_batch_is_durable(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, previously_ran: bool
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    scope = approved.review.scope
    proof = candidate.models / ".candidate-test-execution.json"
    job_directory = scope.job_directory(approved.identifier).stat()

    def retain_proof(_directory: int) -> None:
        raise OSError("could not retire proof")

    def stop_before_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError("could not write pre-launch state")

    with monkeypatch.context() as patch:
        if previously_ran:
            patch.setattr(runtime_candidate_tests, "_retire_execution", retain_proof)
        else:
            patch.setattr(runtime_candidate_tests, "_record_outcome", stop_before_launch)
        run_candidate_tests(approved)
    interrupted = runtime_candidate_tests.read_candidate_tests(scope, approved.identifier)
    visible = runtime_candidate_tests._save_batch(replace(interrupted, stopped=None))
    assert proof.exists()
    fsync = os.fsync

    def fail_replay_sync(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), job_directory):
            raise OSError("batch directory sync interrupted during replay")
        fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_replay_sync)
        with pytest.raises(OSError, match="batch directory sync interrupted"):
            runtime_candidate_tests.reconcile_candidate_tests(visible)

    assert proof.exists()
    runtime_candidate_tests.reconcile_candidate_tests(visible)
    assert not proof.exists()
    assert candidate.verification.call_count == int(previously_ran)


@pytest.mark.parametrize("body_size", [0, 5 * 1024 * 1024])
def test_candidate_tests_never_persist_server_diagnostics_when_smoke_fails(
    candidate: InstalledCandidate, body_size: int
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, *RECIPES))
    secret = b"fake-secret-from-server"

    def opener(request: Request, *, timeout: float) -> Any:
        raise HTTPError(
            request.full_url, 500, "Server error", Message(), BytesIO(secret + b"x" * body_size)
        )

    def fail_verification(recipe: Recipe, *_args: object) -> None:
        from baseline.api import ApiError

        if recipe.name == RECIPES[0]:
            try:
                post_json("http://localhost", "/v1/chat/completions", timeout=1, opener=opener)
            except ApiError as error:
                raise StoppedTrialFailure(str(error)) from error

    candidate.verification.side_effect = fail_verification

    result = run_candidate_tests(approved)

    path = approved.review.scope.job_directory(approved.identifier) / "candidate-tests.json"
    assert secret not in path.read_bytes()
    assert read_json(path)["outcomes"][0]["failure_code"] == "failed_stopped"
    assert [outcome.status for outcome in result.outcomes] == ["failed", "passed"]


def test_run_candidate_tests_checks_all_attachments_before_first_approved_download(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    from runtime_trial_status import installed_trial_attachment

    supply_local_inputs(candidate)
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, job = jobs.read_successful_runtime_build(scope, candidate.result.identifier)
    old_review = review(candidate, RECIPES[1])
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)[RECIPES[1]]
    attached = installed_trial_attachment(
        plan, job, recipe, candidate.models, old_review.installation
    )
    candidate.verification.side_effect = None
    attached.verify("attach")
    other_root = candidate.models.with_name("other-root")
    other_root.mkdir()
    other_candidate = replace(candidate, models=other_root)
    supply_local_inputs(other_candidate)
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)[RECIPES[0]]
    lock = read_json(recipe.directory / "config/models.lock.json")
    missing, _ = next(
        iter(
            strata_weight_sources(
                other_root / recipe.data_subpath, lock, lock["projector"], use_vision=True
            )
        )
    )
    missing.unlink()
    approved = approve_candidate_tests(review(other_candidate, *RECIPES))
    downloads: list[StrataDownload] = []
    monkeypatch.setattr(
        runtime_candidate_tests,
        "fetch_strata_source",
        lambda _root, source, **_kwargs: downloads.append(source),
    )

    result = run_candidate_tests(approved)

    assert result.stopped
    assert not downloads
    assert not missing.exists()
    candidate.verification.assert_called_once()


@pytest.mark.parametrize("legacy_journal", [False, True])
def test_run_candidate_tests_blocks_other_batches_when_root_cleanup_is_unconfirmed(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, legacy_journal: bool
) -> None:
    from test_runtime_build_jobs import DockerBuild
    from test_runtime_trial_cli import ORIGINAL_INSPECT_RESULT

    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    scope = approved.review.scope
    candidate.verification.side_effect = ValueError("process returned but cleanup is unknown")
    run_candidate_tests(approved)
    if legacy_journal:
        (candidate.models / ".candidate-test-execution.json").unlink()
    plan, _ = jobs.read_successful_runtime_build(scope, approved.identifier)
    docker = DockerBuild()
    monkeypatch.setattr(
        jobs,
        "_inspect_result",
        lambda image, job, _: ORIGINAL_INSPECT_RESULT(image, job, docker.capture),
    )
    job = jobs.approve_runtime_build(plan)
    job = jobs.run_runtime_build(scope, job.identifier, run=docker.run, capture=docker.capture)
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)[RECIPES[1]]
    lock = read_json(recipe.directory / "config/models.lock.json")
    missing, _ = next(
        iter(
            strata_weight_sources(
                candidate.models / recipe.data_subpath, lock, lock["projector"], use_vision=True
            )
        )
    )
    missing.unlink()
    other_review = review(replace(candidate, result=job), RECIPES[1])
    assert other_review.downloads
    other_batch = approve_candidate_tests(other_review)
    monkeypatch.setattr(
        runtime_candidate_tests,
        "fetch_strata_source",
        lambda *a, **kw: pytest.fail("unexpected repair"),
    )

    result = run_candidate_tests(other_batch)

    assert "Another candidate test requires reconciliation" in (result.stopped or "")
    assert [outcome.status for outcome in result.outcomes] == ["unrun"]
    candidate.verification.assert_called_once()


def test_reconcile_candidate_tests_declines_when_writer_exited_without_stop_proof(
    candidate: InstalledCandidate,
) -> None:
    supply_local_inputs(candidate)
    approved = approve_candidate_tests(review(candidate, RECIPES[0]))
    candidate.verification.side_effect = ValueError("isolate cleanup failed")
    run_candidate_tests(approved)
    current = runtime_candidate_tests.read_candidate_tests(
        approved.review.scope, approved.identifier
    )

    assert not runtime_candidate_tests.candidate_tests_active(
        approved.review.scope, approved.identifier
    )
    with pytest.raises(ValueError, match="Reconcile the trial"):
        runtime_candidate_tests.reconcile_candidate_tests(current)

    assert (
        runtime_candidate_tests.read_candidate_tests(approved.review.scope, approved.identifier)
        == current
    )
    candidate.verification.assert_called_once()


def test_candidate_tests_active_observes_only_exact_writer_without_creating_guard(
    candidate: InstalledCandidate,
) -> None:
    scope, identifier = (
        jobs.BuildScope(candidate.source, candidate.prefix),
        candidate.result.identifier,
    )
    guard = scope.job_directory(identifier) / "candidate-tests.lock"

    assert not runtime_candidate_tests.candidate_tests_active(scope, identifier)
    assert not guard.exists()
    with file_guard(guard, exclusive=False):
        assert not runtime_candidate_tests.candidate_tests_active(scope, identifier)
    with file_guard(guard, exclusive=True):
        assert runtime_candidate_tests.candidate_tests_active(scope, identifier)
    assert not runtime_candidate_tests.candidate_tests_active(scope, identifier)


def test_run_candidate_tests_records_existing_verification_without_another_launch(
    verified_strata: InstalledCandidate,
) -> None:
    reviewed = review(verified_strata, RECIPES[0])
    batch = approve_candidate_tests(reviewed)

    run_candidate_tests(batch)
    saved = runtime_candidate_tests.read_candidate_tests(reviewed.scope, batch.identifier)
    repeated = approve_candidate_tests(replacement_review(saved, RECIPES[0]))
    result = run_candidate_tests(repeated)

    assert saved.outcomes == (
        CandidateTestOutcome(RECIPES[0], "passed", "Existing verification matched"),
    )
    assert repeated.generation != saved.generation
    assert result.outcomes == saved.outcomes
    verified_strata.verification.assert_called_once()


@pytest.mark.parametrize("candidate", ["strata-tiny"], indirect=True)
def test_run_candidate_tests_repairs_two_selected_strata_recipes_and_retries_only_the_failure(
    candidate: InstalledCandidate, reuse: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical = candidate.models / "recipes" / HISTORICAL_STRATA_RECIPE
    save(historical / "prepared/base/prepared.json", b"historical artifacts")
    historical_before = snapshot(historical)
    recipes = discover_recipes(candidate.prefix / "app/recipes", local=False)
    for name in RECIPES:
        recipe = recipes[name]
        lock = read_json(recipe.directory / "config/models.lock.json")
        projector = lock["projector"]
        for path, spec in strata_weight_sources(
            candidate.models / recipe.data_subpath, lock, projector, use_vision=True
        ):
            if spec["path"] != projector["source"]:
                save(path, spec["path"].encode())

    tools = candidate_tools(candidate.source.parent / "candidate-tool")
    plan, _ = jobs.read_successful_runtime_build(
        jobs.BuildScope(candidate.source, candidate.prefix), candidate.result.identifier
    )
    versions = json.loads(plan.versions)
    reviewed = review_candidate_test_plan(plan, RECIPES, candidate.models)
    mtp = next(item for item in reviewed.downloads if isinstance(item, StrataMtpDownload))
    tool = mtp_tool(mtp, HASHES["mtp.test"])
    (tools / "mtp_fetch.py").write_text(tool)
    projector_fetches: list[str] = []
    mtp_fetches: list[Path] = []
    prepared: list[str] = []
    quantized: list[Path] = []

    def fetch_projector(
        _url: str, name: str, _size: int, offset: int, output: BinaryIO, _check: object
    ) -> None:
        projector_fetches.append(name)
        output.write(name.encode()[offset:])

    def fetch_mtp(stage: Path, repository: str, revision: str, hashes: dict[str, str]) -> None:
        assert (repository, revision, hashes) == (mtp.repository, mtp.revision, HASHES)
        mtp_fetches.append(stage)
        write_source(stage, repository=repository, revision=revision)

    def invoke_mtp_writer(command: list[str], **_kwargs: object) -> None:
        assert command[command.index("--runtime-image") + 1] == candidate.result.image_id
        recipe = Path(command[command.index("--recipe") + 1])
        lock = prepare.read_metadata(
            recipe / "config/models.lock.json",
            expected_sha256=command[command.index("--model-lock-sha256") + 1],
        )
        prepare.fetch_candidate_mtp(
            candidate.models, lock, versions, mtp.strata_source_sha256, tools / "mtp_fetch.py"
        )

    def quantize_projector(source: Path, output: Path) -> None:
        assert source.read_bytes() == source.name.encode()
        quantized.append(output)
        save(output, PROJECTOR_BYTES)

    def prepare_recipe(
        recipe: Recipe, root: Path, donor: str, image: str, **kwargs: object
    ) -> None:
        assert image == candidate.result.image_id
        assert kwargs["verify"] is True
        models = root / recipe.data_subpath
        lock = read_json(recipe.directory / "config/models.lock.json")
        projector_lock = lock.pop("projector")

        def convert(script: str, *args: str) -> None:
            output = Path(args[args.index("--out") + 1])
            match script:
                case "iq_pack.py":
                    shards = strata_pack_inputs(lock, projector_lock)["shards"]
                    write_pack(
                        output,
                        [{**row, "path": Path(row["path"]).name} for row in shards],
                        lock.get("pack", {}).get("compat_bf16", False),
                    )
                case "mtp_pack.py":
                    assert Path(args[args.index("--src") + 1]) == mtp.path
                    save(output, b"draft")
                case "mtp_rt.py":
                    save(output / "dense.bin", b"fixture")
                    save(output / "experts.bin", b"fixture")
                    save(output / "dense.txt", b"tensor bf16 1 1 0 2\n")
                case _:
                    pytest.fail(f"unexpected conversion: {script}")

        local = reuse.LocalPreparation(
            models,
            Path(recipe.runtime).name,
            donor,
            lock,
            projector_lock,
            versions,
            tools,
            HASHES,
            allow_copy=False,
            verify=True,
        )
        local.prepare(
            convert,
            lambda output: prepare.pack_arguments(lock, models, output),
            prepare.prepare_projector,
        )
        prepared.append(recipe.name)

    def smoke(recipe: Recipe, root: Path, _image: str, _logs: Path) -> None:
        lock = read_json(recipe.directory / "config/models.lock.json")
        output = root / recipe.data_subpath / "prepared"
        assert (output / lock["projector"]["path"]).read_bytes() == PROJECTOR_BYTES
        assert (output / Path(recipe.runtime).name / "mtp/rt/draft_vocab.bin").is_file()
        if recipe.name == RECIPES[1] and prepared.count(recipe.name) == 1:
            raise StoppedTrialFailure("synthetic smoke failure after isolate cleanup")

    monkeypatch.setattr(
        runtime_candidate_tests, "docker_query", mtp_image_reader(candidate.result.image_id, tool)
    )
    monkeypatch.setattr(runtime_trial_status, "Q2_EXPERT_BYTES", len(b"fixture"))
    monkeypatch.setattr(runtime_candidate_tests, "run_trial_process", invoke_mtp_writer)
    monkeypatch.setattr(strata_downloads, "_fetch", fetch_projector)
    monkeypatch.setattr(strata_mtp_fetch, "fetch_mtp_tensors", fetch_mtp)
    monkeypatch.setattr(prepare, "quantize_projector", quantize_projector)
    monkeypatch.setattr(upgrade_runtime, "prepare_models", prepare_recipe)
    candidate.verification.side_effect = smoke

    first = execute_review(reviewed, candidate.result.identifier)
    saved = runtime_candidate_tests.read_candidate_tests(
        reviewed.scope, candidate.result.identifier
    )
    retry = runtime_candidate_tests.review_candidate_test_retry(saved)
    second = execute_review(retry)

    assert [item.status for item in first.outcomes] == ["passed", "failed"]
    assert [item.status for item in second.outcomes] == ["passed", "passed"]
    assert [item.recipe_id for item in retry.recipes] == [RECIPES[1]]
    assert first.attempt == second.attempt
    assert len(projector_fetches) == 1
    assert len(mtp_fetches) == 1
    assert len(quantized) == 2
    assert prepared == [*RECIPES, RECIPES[1]]
    assert snapshot(historical) == historical_before
    assert set(candidate.states()) == set(RECIPES)


@pytest.mark.parametrize("candidate", ["exl3", "exl3-no-draft"], indirect=True)
def test_run_candidate_tests_repairs_only_locked_exl3_files_for_selected_features(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, EXL3_RECIPE)
    lock = read_json(candidate.prefix / "app/recipes" / EXL3_RECIPE / "config/models.lock.json")
    use_draft = reviewed.recipes[0].draft == "on"
    bundles = [lock["target"], *([lock["draft"]] if use_draft else [])]
    expected = [
        f"https://huggingface.co/{bundle['repo_id']}/resolve/{bundle['revision']}/{file}"
        for bundle in bundles
        for file in bundle["inventory"]
    ]
    fetched: list[str] = []
    local: list[str] = []

    def fetch(
        url: str, name: str, _size: int, offset: int, output: BinaryIO, _check: object
    ) -> None:
        fetched.append(url)
        output.write(name.encode()[offset:])

    def prepare_local(
        recipe: Recipe, root: Path, _donor: str, image: str, **options: object
    ) -> None:
        assert image == candidate.result.image_id
        assert recipe.name == EXL3_RECIPE
        assert options["verify"] is True
        for bundle in bundles:
            folder = source_path(root, bundle)
            for filename, spec in locked_files(bundle).items():
                check_locked_file(folder / filename, spec, verify=True)
        local.append(recipe.draft)

    monkeypatch.setattr(strata_downloads, "_fetch", fetch)
    monkeypatch.setattr(upgrade_runtime, "prepare_models", prepare_local)
    first = reviewed.downloads[0]
    assert isinstance(first, Exl3Download)
    # A valid restored file satisfies the approval without a network request.
    save(first.path, first.filename.encode())

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["passed"]
    assert fetched == expected[1:]
    assert local == [reviewed.recipes[0].draft]
    if not use_draft:
        assert not source_path(candidate.models, lock["draft"]).exists()


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_review_candidate_tests_rejects_different_inventories_for_one_bundle_path(
    candidate: InstalledCandidate,
) -> None:
    reviewed = review(candidate, EXL3_RECIPE)
    (target,) = reviewed.recipes
    folder = reviewed.downloads[0].path.parent
    omitted = next(
        issue
        for issue in target.prerequisites
        if issue.path is not None and issue.path.parent == folder
    )
    conflicting = replace(
        target,
        recipe_id="another-exl3-recipe",
        prerequisites=tuple(issue for issue in target.prerequisites if issue != omitted),
    )
    grouped = replace(reviewed, recipes=(target, conflicting))

    with pytest.raises(ValueError, match="Conflicting EXL3 bundle inventory"):
        approve_candidate_tests(grouped)


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_run_candidate_tests_resumes_only_the_approved_exl3_file_after_interruption(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = approve_candidate_tests(review(candidate, EXL3_RECIPE))
    source = saved.review.downloads[0]
    assert isinstance(source, Exl3Download)
    calls: list[tuple[str, int]] = []

    def fetch(
        url: str, name: str, _size: int, offset: int, output: BinaryIO, _check: object
    ) -> None:
        calls.append((url, offset))
        if len(calls) == 1:
            output.write(name.encode()[:1])
            raise OSError("connection interrupted")
        output.write(name.encode()[offset:])

    monkeypatch.setattr(strata_downloads, "_fetch", fetch)

    first = run_candidate_tests(saved)
    assert not source.path.exists()
    assert first.outcomes[0].status == "unrun"
    second = run_candidate_tests(
        runtime_candidate_tests.read_candidate_tests(saved.review.scope, saved.identifier)
    )

    assert second.outcomes[0].status == "passed"
    assert calls[:2] == [(calls[0][0], 0), (calls[0][0], 1)]
    assert source.path.read_bytes() == source.filename.encode()


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_run_candidate_tests_resumes_when_interrupted_at_exl3_file_publication(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = approve_candidate_tests(review(candidate, EXL3_RECIPE))
    source = saved.review.downloads[0]
    assert isinstance(source, Exl3Download)
    requested: list[str] = []
    fsync = os.fsync
    unlink = os.unlink

    def fetch(url: str, name: str, _size: int, offset: int, out: BinaryIO, _check: object) -> None:
        requested.append(url)
        out.write(name.encode()[offset:])

    def interrupt_at_destination(descriptor: int) -> None:
        if source.path.exists() and os.path.samestat(
            os.fstat(descriptor), source.path.parent.stat()
        ):
            raise KeyboardInterrupt
        fsync(descriptor)

    def interrupt_between_link_and_unlink(name: str, *, dir_fd: int | None = None) -> None:
        if name.endswith(".part") and source.path.exists():
            raise KeyboardInterrupt
        unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(strata_downloads, "_fetch", fetch)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_at_destination)
        patch.setattr(os, "unlink", interrupt_between_link_and_unlink)
        first = run_candidate_tests(saved)
    assert first.outcomes[0].status == "unrun"
    assert source.path.stat().st_nlink == 1
    approved = runtime_candidate_tests.read_candidate_tests(saved.review.scope, saved.identifier)

    second = run_candidate_tests(approved)

    assert second.outcomes[0].status == "passed"
    assert requested.count(requested[0]) == 1


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_run_candidate_tests_refuses_corrupt_existing_exl3_bytes_without_overwriting(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, EXL3_RECIPE)
    source = reviewed.downloads[0]
    assert isinstance(source, Exl3Download)
    wrong_bytes = b"x" * source.size_bytes
    save(source.path, wrong_bytes)
    monkeypatch.setattr(strata_downloads, "_fetch", lambda *_: pytest.fail("unexpected download"))

    result = execute_review(reviewed)

    assert result.outcomes[0].status == "unrun"
    assert "approved download" in (result.stopped or "").lower()
    assert source.path.read_bytes() == wrong_bytes
    candidate.verification.assert_not_called()


@pytest.mark.parametrize("candidate", ["comfyui-tiny"], indirect=True)
def test_run_candidate_tests_repairs_only_comfyui_smoke_checkpoint_under_scoped_guards(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, "comfyui")
    (source,) = reviewed.downloads
    assert isinstance(source, ComfyCheckpointDownload)
    requested: list[str] = []

    def fetch(checkpoint: Checkpoint, stage: Path, offset: int) -> None:
        assert conflicting_flock({candidate.prefix / "locks/trial-writers.lock": True}) is not None
        assert conflicting_flock({candidate.prefix / ".install.lock": True}) is not None
        assert conflicting_flock({candidate.models / ".comfyui-data.lock": False}) is not None
        assert conflicting_flock({candidate.models / ".lifecycle.lock": False}) is not None
        requested.append(checkpoint.url)
        save(stage, checkpoint.filename.encode()[offset:])

    monkeypatch.setattr(prepare_comfyui_models, "download_remaining", fetch)
    monkeypatch.setattr(
        prepare_comfyui_models, "load_workflow", lambda *_: pytest.fail("workflow not approved")
    )

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["passed"]
    assert requested == [source.checkpoint.url]
    assert source.path.read_bytes() == source.checkpoint.filename.encode()
    assert set((candidate.models / "models").iterdir()) == {source.path.parent}
    prepare_comfyui_models.require_checkpoint_verification_record(
        source.checkpoint, source.path, candidate.prefix
    )


def test_run_candidate_tests_rejects_incompatible_mtp_tool_before_any_approved_download(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = review(candidate, *RECIPES)
    source = next(item for item in reviewed.downloads if isinstance(item, StrataMtpDownload))
    monkeypatch.setattr(
        runtime_candidate_tests,
        "docker_query",
        mtp_image_reader(candidate.result.image_id, mtp_tool(replace(source, revision="e" * 40))),
    )
    monkeypatch.setattr(
        runtime_candidate_tests, "_repair_source", lambda *_: pytest.fail("unexpected download")
    )

    result = execute_review(reviewed)

    assert [item.status for item in result.outcomes] == ["unrun", "unrun"]
    assert "approved download" in (result.stopped or "").lower()
    assert not source.path.exists()
    candidate.verification.assert_not_called()


def test_run_candidate_tests_rejects_corrupt_local_mtp_before_another_download(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = candidate.source / "recipes" / RECIPES[0]
    mtp = read_json(recipe / "config/models.lock.json")["mtp"]
    cache = strata_mtp_cache(candidate.models, mtp["repository"], mtp["revision"])
    write_source(cache, repository=mtp["repository"], revision=mtp["revision"])
    reviewed = review(candidate, RECIPES[0])
    assert reviewed.downloads
    assert any(
        item.action == "local" and isinstance(item.download, StrataMtpDownload)
        for item in reviewed.recipes[0].prerequisites
    )
    tensor = cache / "tensors/mtp.test.bin"
    tensor.write_bytes(b"\0" * tensor.stat().st_size)
    monkeypatch.setattr(
        runtime_candidate_tests, "_repair_source", lambda *_: pytest.fail("unexpected download")
    )

    result = execute_review(reviewed)

    assert result.outcomes[0].status == "unrun"
    assert "approved download" in (result.stopped or "").lower()
    candidate.verification.assert_not_called()


def test_read_candidate_tests_accepts_legacy_strata_approval_without_enabling_new_repairs(
    candidate: InstalledCandidate,
) -> None:
    reviewed = review(candidate, RECIPES[0])
    approved = approve_candidate_tests(reviewed)
    journal = reviewed.scope.job_directory(approved.identifier) / "candidate-tests.json"
    record = json.loads(journal.read_text())
    record["schema"] = 1
    del record["review"]["repair_schema"]
    for item in record["review"]["recipes"][0]["prerequisites"]:
        if (download := item["download"]) is not None and download.pop("kind") == "strata-mtp":
            item.update(action="fetch-blocked", download=None)
    journal.write_text(json.dumps(record))

    legacy = runtime_candidate_tests.read_candidate_tests(reviewed.scope, approved.identifier)
    result = run_candidate_tests(legacy)

    assert legacy.schema == 1
    assert all(isinstance(source, StrataDownload) for source in legacy.review.downloads)
    assert result.outcomes[0].status == "unrun"
    assert "blocked" in (result.stopped or "").lower()


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_review_candidate_tests_omits_exl3_draft_source_when_donor_conversion_matches(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", name=EXL3_RECIPE, local=False)[
        EXL3_RECIPE
    ]
    lock = read_json(recipe.directory / "config/models.lock.json")
    release = Path(recipe.runtime).name if "/" in recipe.runtime else "base"
    prepared = prepared_root(candidate.models / recipe.data_subpath, release)
    write_conversion(conversion_path(prepared, lock), lock, {"runtime": "fixture"})

    reviewed = review(candidate, EXL3_RECIPE)

    assert {item.path.parent for item in reviewed.downloads} == {
        source_path(candidate.models, lock["target"])
    }
    assert any(
        item.summary == "Reuse compatible EXL3 draft" for item in reviewed.recipes[0].prerequisites
    )


@pytest.mark.parametrize("candidate", ["exl3"], indirect=True)
def test_run_candidate_tests_checks_reusable_exl3_draft_hash_before_target_fetch(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", name=EXL3_RECIPE, local=False)[
        EXL3_RECIPE
    ]
    lock = read_json(recipe.directory / "config/models.lock.json")
    release = Path(recipe.runtime).name if "/" in recipe.runtime else "base"
    prepared = prepared_root(candidate.models / recipe.data_subpath, release)
    conversion = conversion_path(prepared, lock)
    write_conversion(conversion, lock, {"runtime": "fixture"})
    reviewed = review(candidate, EXL3_RECIPE)
    assert reviewed.downloads
    (weights,) = conversion.glob("*.safetensors")
    info = weights.stat()
    weights.write_bytes(b"\0" * info.st_size)
    os.utime(weights, ns=(info.st_atime_ns, info.st_mtime_ns))
    monkeypatch.setattr(
        runtime_candidate_tests, "_repair_source", lambda *_: pytest.fail("unexpected download")
    )

    result = execute_review(reviewed)

    assert result.stopped is not None
    assert result.outcomes[0].status == "unrun"
    candidate.verification.assert_not_called()


def test_approve_candidate_tests_rejects_conflicting_local_and_fetch_pins_for_shared_destination(
    candidate: InstalledCandidate,
) -> None:
    reviewed = review(candidate, *RECIPES)
    left, right = reviewed.recipes
    item = next(row for row in left.prerequisites if isinstance(row.download, StrataDownload))
    assert isinstance(item.download, StrataDownload)
    conflicting = replace(item.download, sha256="b" * 64)
    modified = replace(
        right,
        prerequisites=(*right.prerequisites, replace(item, action="local", download=conflicting)),
    )

    with pytest.raises(ValueError, match="Conflicting candidate download scope"):
        approve_candidate_tests(replace(reviewed, recipes=(left, modified)))

    assert not (
        reviewed.scope.job_directory(candidate.result.identifier) / "candidate-tests.json"
    ).exists()


@pytest.mark.parametrize("candidate", ["strata-tiny"], indirect=True)
@pytest.mark.parametrize(
    "change",
    [
        "producer",
        "late-donor",
        "converter",
        "tensor-pins",
        "late-stale-donor",
        "gguf",
        "local-tensors",
        "corrupt-local-tensors",
        "missing-gguf-producer",
        "late-missing-gguf-producer",
        "old-local",
        "old-local-compatible",
        "malformed-converters",
        "malformed-converters-after-review",
    ],
)
def test_run_candidate_tests_checks_mtp_donor_against_verified_image_before_fetch(
    candidate: InstalledCandidate, change: str, monkeypatch: pytest.MonkeyPatch, reuse: ModuleType
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, _ = jobs.read_successful_runtime_build(scope, candidate.result.identifier)
    versions = json.loads(plan.versions)
    recipe = discover_recipes(candidate.prefix / "app/recipes", name=RECIPES[0], local=False)[
        RECIPES[0]
    ]
    lock = read_json(recipe.directory / "config/models.lock.json")
    donor = candidate.models / recipe.data_subpath / "prepared" / Path(recipe.runtime).name
    tools = candidate_tools(candidate.source.parent / "mtp-donor")
    checksums = {name: sha256(tools / name) for name in ("mtp_pack.py", "mtp_rt.py", "_paths.py")}
    with monkeypatch.context() as preview:
        preview.setattr(
            runtime_candidate_tests, "docker_query", lambda *_: pytest.fail("review read the image")
        )
        early_review = review_candidate_test_plan(plan, RECIPES[:1], candidate.models)
    late = change in ("late-donor", "late-stale-donor", "late-missing-gguf-producer")
    if late:
        mtp = next(item for item in early_review.recipes[0].prerequisites if "MTP" in item.summary)
        assert mtp.action == "fetch"
        assert "only if" in mtp.detail

    draft = donor / "mtp/rt"
    save(draft / "dense.txt", b"tensor bf16 1 1 0 2\n")
    save(draft / "dense.bin", b"ok")
    save(draft / "experts.bin", b"tiny")
    save(draft / "draft_vocab.bin", b"vocab")
    monkeypatch.setattr(runtime_trial_status, "Q2_EXPERT_BYTES", 4)
    producer = (
        {**versions, "fixture": "different build metadata"} if change == "producer" else versions
    )
    record: dict[str, Any] = {
        "inputs": {
            **strata_mtp_inputs(lock),
            "tensors": {"mtp.test": "f" * 64} if change == "tensor-pins" else HASHES,
        },
        "tools": {"llama_cpp": versions["sources"]["llama_cpp"], **checksums},
        "producer": producer,
        "files": inventory(draft),
    }
    use_intermediate = change in ("gguf", "missing-gguf-producer", "late-missing-gguf-producer")
    if use_intermediate or change in ("converter", "late-stale-donor", "old-local"):
        record["tools"]["mtp_rt.py"] = "e" * 64
    models = {key: value for key, value in lock.items() if key != "projector"}
    save(
        donor / "prepared.json",
        json.dumps({"models": models, "image": producer, "artifact_schema": 1}).encode(),
    )
    artifacts: dict[str, Any] = {"schema": 1, "mtp": record}
    if use_intermediate:
        name = f"mtp-{lock['mtp']['expert_quantization']}.gguf"
        save(draft.parent / name, b"quantized")
        artifacts["mtp_gguf"] = {
            "inputs": record["inputs"],
            "tools": {key: value for key, value in record["tools"].items() if key != "mtp_rt.py"},
            "files": inventory(draft.parent, [name]),
        }
        if change == "gguf":
            artifacts["mtp_gguf"]["producer"] = producer
    if change in ("local-tensors", "corrupt-local-tensors"):
        shutil.rmtree(draft)
        artifacts.pop("mtp")
        write_source(
            draft.parent, repository=lock["mtp"]["repository"], revision=lock["mtp"]["revision"]
        )
        if change == "corrupt-local-tensors":
            (draft.parent / "tensors/mtp.test.bin").write_bytes(b"zzzz")
    if change == "malformed-converters":
        record["tools"] = None
    save(donor / "artifacts.json", json.dumps(artifacts).encode())
    with monkeypatch.context() as preview:
        preview.setattr(
            runtime_candidate_tests, "docker_query", lambda *_: pytest.fail("review read the image")
        )
        reviewed = (
            early_review
            if late
            else review_candidate_test_plan(plan, RECIPES[:1], candidate.models)
        )
    mtp = next(item for item in reviewed.recipes[0].prerequisites if "MTP" in item.summary)
    if change in ("old-local", "old-local-compatible"):
        (target,) = reviewed.recipes
        previous = replace(
            mtp,
            action="local",
            summary="Check prepared MTP inputs",
            detail=f"{donor}: check MTP compatibility against the verified image.",
            path=donor,
        )
        reviewed = replace(
            reviewed,
            recipes=(
                replace(
                    target,
                    prerequisites=tuple(previous if i == mtp else i for i in target.prerequisites),
                ),
            ),
        )
    elif change in ("missing-gguf-producer", "malformed-converters"):
        assert mtp.blocks_verification
    elif change in ("local-tensors", "corrupt-local-tensors"):
        assert mtp.action == "local"
    else:
        assert mtp.action == "fetch"
        assert isinstance(mtp.download, StrataMtpDownload)
        assert mtp.download in reviewed.downloads
    assert reviewed.attempt is None
    if change == "malformed-converters-after-review":
        record["tools"] = None
        save(donor / "artifacts.json", json.dumps(artifacts).encode())
    fetched: list[StrataDownload | StrataMtpDownload] = []

    def repair(
        _review: CandidateTestReview, source: StrataDownload | StrataMtpDownload, *_: object
    ) -> None:
        fetched.append(source)
        if isinstance(source, StrataMtpDownload):
            write_source(source.path, repository=source.repository, revision=source.revision)
        else:
            save(source.path, source.filename.encode())

    monkeypatch.setattr(runtime_candidate_tests, "_repair_source", repair)

    result = execute_review(reviewed, candidate.result.identifier)

    if change in (
        "producer",
        "late-donor",
        "gguf",
        "local-tensors",
        "converter",
        "tensor-pins",
        "old-local-compatible",
    ):
        assert result.stopped is None
        assert [item.status for item in result.outcomes] == ["passed"]
        assert any(isinstance(source, StrataDownload) for source in fetched)
        mtp_fetches = [source for source in fetched if isinstance(source, StrataMtpDownload)]
        assert mtp_fetches == ([mtp.download] if change in ("converter", "tensor-pins") else [])
    else:
        assert result.outcomes[0].status == "unrun"
        assert result.stopped is not None
        assert not fetched
        candidate.verification.assert_not_called()

    if change in ("producer", "local-tensors", "corrupt-local-tensors", "missing-gguf-producer"):
        monkeypatch.setattr(reuse, "Q2_EXPERT_BYTES", 4)
        local = reuse.LocalPreparation(
            candidate.models / recipe.data_subpath,
            "v0.0.0",
            donor.name,
            models,
            None,
            versions,
            tools,
            HASHES,
            allow_copy=False,
            verify=True,
        )
        stage = donor.parent / "offline-stage"
        stage.mkdir()
        if change == "local-tensors":
            assert local.local_mtp_source() == draft.parent
            return
        if change == "corrupt-local-tensors":
            with pytest.raises(ValueError, match="MTP tensor checksum mismatch"):
                local.local_mtp_source()
            return
        if change == "missing-gguf-producer":
            with pytest.raises(ValueError, match="Incomplete MTP GGUF receipt"):
                local.prepare_mtp(stage, lambda *_: pytest.fail("unexpected offline converter"))
            return
        output = local.prepare_mtp(stage, lambda *_: pytest.fail("unexpected offline converter"))
        assert (stage / "mtp/rt/experts.bin").samefile(draft / "experts.bin")
        assert output["mtp"]["producer"] == producer
