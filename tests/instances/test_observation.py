from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import canonical
from llm_recipes.infrastructure.database.endpoints import Endpoints
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, ready, start
from tests.instances.test_providers import configured
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API


def test_observe_keeps_launch_settings_after_profile_edit(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    start(app, profile)
    edited = replace(profile.draft, settings=(("context", 4096), ("compat_bf16", False)))
    app.profiles().edit(profile.id, profile.revision, edited)

    (row,) = app.observe(Workspace.INSTANCES).rows

    facts = dict(row.details)
    assert facts["context"] == 8192
    assert facts["vision"] is False
    assert facts["mtp"] is False
    assert facts["compat_bf16"] is True
    assert not {"draft", "cache_bits", "settings", "argv", "inference", "tools"} & facts.keys()


def test_observe_omits_inactive_draft_precision_for_tabbyapi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile, _ = configured(tmp_path, "tabbyapi", External(), monkeypatch)
    plan = preview(app, Request("prepare", profile.id))
    assert app.run_worker(approve(app, plan, "prepare"), 1).state == JobState.SUCCEEDED
    start(app, profile)

    (row,) = app.observe(Workspace.INSTANCES).rows

    facts = dict(row.details)
    assert facts["context"] == 4096
    assert facts["cache_bits"] == 4
    assert facts["draft"] is False
    assert not {"draft_bits", "vision", "mtp", "compat_bf16"} & facts.keys()


def test_verify_runs_queued_review_from_before_request_preview(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    app = replace(app, verifier=Verifier(api))
    (row,) = app.observe(Workspace.INSTANCES).rows
    request = Request("instances.verify", instance.key)
    observed = dict(row.details)
    review = replace(
        preview(app, request),
        facts=(
            ("port", 5190),
            ("service", observed["service"]),
            ("revision", row.revision),
            ("served_id", "local-api"),
            ("checks", "[]"),
            ("request", "{}"),
        ),
    )
    receipt = app.jobs.admit(review, "queued-verify")

    result = app.run_worker(receipt.job_id, 1)

    assert result.state == JobState.SUCCEEDED
    assert [path for _, path, body in api.requests if body] == ["/v1/chat/completions"]


def test_observe_reports_busy_during_benchmark_lease(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    ports = Endpoints(app.store)
    lease = ports.borrow(5190, instance, "benchmark")

    (borrowed,) = app.observe(Workspace.INSTANCES).rows
    ports.finish(lease, instance)
    (idle,) = app.observe(Workspace.INSTANCES).rows

    assert dict(borrowed.details)["busy"] is True
    assert dict(idle.details)["busy"] is False


def test_observe_ignores_unrelated_verification_with_matching_input(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    unrelated = Resource(
        "other-check",
        Kind.VERIFICATION,
        "Unrelated check",
        canonical({"model": "passed", "inference": "passed"}),
        (("instance", instance.key),),
        "other-owner",
    )
    app.instances().catalog.publish((unrelated,))

    (row,) = app.observe(Workspace.INSTANCES).rows

    assert "inference" not in dict(row.details)


def test_observe_reports_mixed_inference_after_conflicting_probes(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api", content="")
    app = replace(app, verifier=Verifier(api))
    verify = Request("instances.verify", instance.key)

    failed = app.run_worker(approve(app, preview(app, verify), "failed"), 1)
    (first,) = app.observe(Workspace.INSTANCES).rows
    api.content = "ready"
    passed = app.run_worker(approve(app, preview(app, verify), "passed"), 1)
    (second,) = app.observe(Workspace.INSTANCES).rows

    assert failed.state == JobState.FAILED
    assert dict(first.details)["inference"] == "failed"
    assert passed.state == JobState.SUCCEEDED
    assert dict(second.details)["inference"] == "mixed"
    assert len([body for _, _, body in api.requests if body]) == 2


def test_observe_reports_only_historical_inference_when_model_is_not_advertised(
    tmp_path: Path,
) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    app = replace(app, verifier=Verifier(api))
    verify = Request("instances.verify", instance.key)
    plan = preview(app, verify)
    assert not api.requests
    job = app.run_worker(approve(app, plan, "verify"), 1)
    assert job.state == JobState.SUCCEEDED
    (before,) = app.observe(Workspace.INSTANCES).rows
    assert dict(before.details)["inference"] == "passed"

    api.listing = b'{"data":[{"id":"unexpected-model"}]}'
    (mismatch,) = app.observe(Workspace.INSTANCES).rows

    assert mismatch.key == before.key == instance.key
    assert mismatch.state == "Model mismatch"
    assert "connect" not in mismatch.actions
    facts = dict(mismatch.details)
    assert facts["served_id"] == "local-api"
    assert facts["historical_inference"] == "passed"
    assert "inference" not in facts


def test_observe_excludes_inference_after_container_replacement(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    app = replace(app, verifier=Verifier(api))
    verify = Request("instances.verify", instance.key)
    job = app.run_worker(approve(app, preview(app, verify), "verify"), 1)
    assert job.state == JobState.SUCCEEDED
    (original,) = app.observe(Workspace.INSTANCES).rows

    stop = Request("instances.stop", instance.key, (("revision", original.revision),))
    assert app.run_worker(approve(app, preview(app, stop), "stop"), 1).state == JobState.SUCCEEDED
    restart = Request("instances.start", profile.id)
    job = app.run_worker(approve(app, preview(app, restart), "restart"), 1)
    assert job.state == JobState.SUCCEEDED
    (current,) = app.observe(Workspace.INSTANCES).rows

    assert current.key != instance.key
    assert dict(original.details)["inference"] == "passed"
    assert "tools" not in dict(original.details)
    assert "inference" not in dict(current.details)
