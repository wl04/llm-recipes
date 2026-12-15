from dataclasses import asdict
from importlib.resources import files

import pytest

from llm_recipes.application.contracts import Finding, Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Reason, canonical
from llm_recipes.domain.json_input import document


class Inventory:
    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.INSTANCES:
            return Snapshot(scope, "s", "1", 5, problem=Reason.DENIED, blockers=("Docker",))
        return Snapshot(scope, "s", "1", 5, (Row(subject or "a", "1", "A", "ready"),))

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        return (Finding(target or scope, "warning", "Access required", 5, Reason.DENIED),)


@pytest.fixture
def observations() -> Observations:
    return Inventory()


def test_observe_reports_inaccessible_inventory_in_serialized_snapshot(
    observations: Observations,
) -> None:
    snapshot = observations.observe(Workspace.INSTANCES)

    result = document(canonical(asdict(snapshot)).encode())
    assert result["problem"] == "denied"
    assert result["blockers"] == ["Docker"]
    assert observations.diagnose("instances")[0].reason == Reason.DENIED


def test_workspace_order_matches_installed_interface() -> None:
    raw = files("llm_recipes").joinpath("resources/interface.json").read_bytes()

    assert document(raw)["workspaces"] == [item.value for item in Workspace]


def test_estimate_preserves_unknown_component_when_serialized() -> None:
    from llm_recipes.application.contracts import Allocation, Estimate

    estimate = Estimate((Allocation("gpu:1", "cache", None, "unknown"),), None, "unknown")

    assert '"bytes":null' in canonical(asdict(estimate))
    assert estimate.peak_disk is None


def test_instance_key_distinguishes_same_container_id_on_another_daemon() -> None:
    from llm_recipes.application.contracts import InstanceKey

    first = InstanceKey("unix:///docker", "one", "a" * 64)
    second = InstanceKey("unix:///docker", "two", "a" * 64)

    assert first != second
    assert first.key != second.key


def test_preview_returns_changed_review_without_admission_for_stale_revision() -> None:
    from dataclasses import replace

    from llm_recipes.application.contracts import Admissions, Request
    from llm_recipes.domain.contracts import Review
    from tests.contracts.fakes import Approvals

    observed = Inventory().observe(Workspace.PROFILES)
    fake = Approvals(observed)
    port: Admissions = fake
    review = port.preview(Request("start", "a"), observed)
    fake.current = replace(observed, revision="2")

    changed = port.approve(review, "submission")

    assert isinstance(changed, Review)
    assert changed.digest != review.digest
    assert port.inspect_submission("submission") is None


def test_submission_raises_on_unavailable_receipt_store() -> None:
    from llm_recipes.domain.contracts import Problem
    from tests.contracts.fakes import Approvals

    fake = Approvals(Inventory().observe(Workspace.PROFILES), available=False)

    with pytest.raises(Problem) as failure:
        fake.inspect_submission("submission")

    assert failure.value.reason == Reason.UNAVAILABLE


def test_stop_refuses_replacement_with_same_name() -> None:
    from dataclasses import replace

    from llm_recipes.application.contracts import InstanceKey, Lifecycle
    from llm_recipes.domain.contracts import Problem
    from tests.contracts.fakes import Service

    target = InstanceKey("unix:///docker", "host", "a" * 64)
    port: Lifecycle = Service(replace(target, container="b" * 64))

    with pytest.raises(Problem) as failure:
        port.stop(target)

    assert failure.value.reason == Reason.CHANGED
