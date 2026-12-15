from dataclasses import replace

from llm_recipes.application.preparation.planner import Planner
from llm_recipes.domain.contracts import canonical
from llm_recipes.tui.reviews.presentation import details, difference, summary
from tests.preparation.fixtures import Engine
from tests.preparation.test_planner import PREPARE, VERIFY


def test_details_explains_resources_and_capacity_before_low_level_receipts() -> None:
    plan = Planner("store", Engine()).plan(PREPARE)

    evidence = details(plan)

    assert evidence.index("Resources:") < evidence.index("Inputs:")
    assert "endpoint: localhost:5190" in evidence
    assert "context: 4096" in evidence
    assert "gpu:cpu-fixture:1 / weights: 71 B" in evidence
    assert "host /" in evidence
    assert r"\"" not in evidence
    assert "disabled / unknown" not in evidence


def test_summary_exposes_temporary_lifecycle_and_ports_before_expansion() -> None:
    plan = Planner("store", Engine()).plan(VERIFY)

    text = summary(plan, False)

    assert "temporary" in text
    assert "5190" in text
    assert "5191" in text
    assert "Additional disk: 155 B" in text
    assert "Memory: fits" in text


def test_difference_explains_effective_settings_without_dumping_unchanged_values() -> None:
    engine = Engine()
    planner = Planner("store", engine)
    before = planner.plan(PREPARE)
    engine.context = 8192

    changes = difference(before, planner.plan(PREPARE))

    assert "settings.context" in changes
    assert "4096" in changes
    assert "8192" in changes
    assert "settings.vision" not in changes
    assert r"\"" not in changes


def test_details_preserves_unrecognized_fields_without_reinterpreting_user_text() -> None:
    plan = Planner("store", Engine()).plan(PREPARE)
    malformed = replace(plan, facts=(("resources", "not json"), ("label", canonical("\x1b[0m"))))

    evidence = details(malformed)

    assert "not json" in evidence
    assert "[0m" in evidence
    assert "\x1b" not in evidence


def test_details_distinguishes_integer_and_string_choices_with_equal_labels() -> None:
    plan = Planner("store", Engine()).plan(PREPARE)
    number = replace(plan, facts=(("settings", canonical({"mode": 1})),))
    text = replace(plan, facts=(("settings", canonical({"mode": "1"})),))

    assert "mode: 1" in details(number)
    assert 'mode: "1"' in details(text)


def test_summary_exposes_larger_staging_and_memory_warning_for_secondary_profile() -> None:
    from llm_recipes.application.contracts import Request
    from llm_recipes.application.preparation import Target

    class Larger(Engine):
        def resolve(self, request: Request) -> Target:
            if request.target == "two":
                secondary = Engine(context=8192).resolve(request)
                assert secondary.estimate
                return replace(secondary, estimate=replace(secondary.estimate, peak_disk=500))
            target = super().resolve(request)
            needs = []
            for item in target.needs:
                step = item.producer
                if step and item.key == "check:two":
                    settings = canonical({**dict(target.settings), "context": 8192})
                    fields = {**dict(step.inputs), "settings": settings}
                    step = replace(step, inputs=tuple(fields.items()))
                needs.append(replace(item, producer=step))
            return replace(target, needs=tuple(needs))

    plan = Planner("store", Larger()).plan(VERIFY)
    text = summary(plan, False)

    assert "Peak disk: 500 B" in text
    assert "Memory: warning" in text
    assert "Warning: two:" in text
    assert "exceeds" in text
    assert "two" in details(plan)
    assert "context: 8192" in details(plan)


def test_details_preserves_distinct_verification_profile_ids_that_differ_only_by_case() -> None:
    plan = Planner("store", Engine()).plan(PREPARE)
    facts = (
        ("verify:alpha:identity", canonical({"hardware": "first"})),
        ("verify:ALPHA:identity", canonical({"hardware": "second"})),
    )

    evidence = details(replace(plan, facts=facts))

    assert "Verify alpha / Identity:\n  hardware: first" in evidence
    assert "Verify ALPHA / Identity:\n  hardware: second" in evidence
