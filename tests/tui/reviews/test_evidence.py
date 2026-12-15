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
