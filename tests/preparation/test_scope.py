from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.preparation import Target
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.domain.contracts import Problem, Reason, Step
from llm_recipes.domain.preparation import Need, State
from tests.preparation.fixtures import Engine
from tests.preparation.test_execution import admit, start
from tests.preparation.test_planner import BUILD, PREPARE, VERIFY


@dataclass
class Invalid(Engine):
    issue: str = ""

    def resolve(self, request: Request) -> Target:
        target = super().resolve(request)
        needs = []
        for item in target.needs:
            step = item.producer
            if step and step.kind == "verify" and step.target == "check:two":
                if self.issue == "other image":
                    extra = Step("build-image", "other", requires=("bundle",), access=("docker",))
                    needs.append(Need("runtime", "other", State.MISSING, extra))
                    step = replace(step, requires=("other",))
                elif self.issue == "no image":
                    step = replace(step, requires=("main",))
                elif self.issue == "unbound":
                    step = replace(step, inputs=(("profile", "two"), ("lifecycle", "temporary")))
                elif self.issue == "persistent":
                    step = replace(
                        step,
                        inputs=tuple(
                            (k, "persistent" if k == "lifecycle" else v) for k, v in step.inputs
                        ),
                    )
            if step and step.kind == "download" and self.issue == "hidden network":
                step = replace(step, access=())
            if step and step.kind == "build-image" and self.issue == "gpu build":
                step = replace(step, access=("docker", "gpu"))
            needs.append(replace(item, producer=step))
        return replace(target, needs=tuple(needs))


@pytest.mark.parametrize("issue", ["no image", "other image", "unbound", "persistent"])
def test_plan_refuses_unbound_temporary_service_when_adapter_changes_scope(issue: str) -> None:
    with pytest.raises(Problem):
        Planner("store", Invalid(issue=issue)).plan(VERIFY)


@pytest.mark.parametrize(
    ("intent", "issue"), [(BUILD, "gpu build"), (replace(PREPARE, offline=True), "hidden network")]
)
def test_plan_refuses_misdeclared_access_before_review(intent: Request, issue: str) -> None:
    with pytest.raises(Problem):
        Planner("store", Invalid(issue=issue)).plan(intent)


def test_plan_reserves_exact_ports_and_devices_only_for_selected_tests() -> None:
    planner = Planner("store", Engine())

    verify = planner.plan(VERIFY)
    ordinary = planner.plan(PREPARE)

    assert {"port:5190", "port:5191", "gpu:cpu-fixture:1"} <= set(verify.claims)
    assert not any(c.startswith(("port:", "gpu:")) for c in ordinary.claims)
    assert {dict(s.inputs)["port"] for s in verify.steps if s.kind == "verify"} == {5190, 5191}


def test_retry_omits_gpu_and_endpoint_claims_when_only_conversion_failed(tmp_path: Path) -> None:
    engine = Engine(fail="packed")
    app = start(tmp_path, engine)
    receipt = admit(app, VERIFY)
    failed = app.run_worker(receipt.job_id, 1)
    assert failed.state == JobState.FAILED

    retry = app.operations().retry_failed(failed.id, failed.revision)

    assert retry.claims == ("slot:packed",)


def test_retry_refuses_to_switch_source_when_failed_producer_has_same_name(tmp_path: Path) -> None:
    engine = Engine(fail="packed")
    app = start(tmp_path, engine)
    receipt = admit(app)
    failed = app.run_worker(receipt.job_id, 1)
    engine.source = "replacement"

    with pytest.raises(Problem) as error:
        app.operations().retry_failed(failed.id, failed.revision)

    assert error.value.reason == Reason.CHANGED
