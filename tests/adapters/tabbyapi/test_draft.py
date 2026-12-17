from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters import tabbyapi
from llm_recipes.application.models import Variant
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.capacity import Fit
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.storage.discovery import discover_import, inspect_local

from .fixture import write_model


@pytest.fixture
def source(tmp_path: Path) -> Variant:
    (variant,) = inspect_local(write_model(tmp_path / "hf", native=False, split=True)).variants
    return variant


@pytest.mark.parametrize(("native", "compatible"), [(True, True), (False, True), (False, False)])
def test_resolve_accepts_imported_draft_only_when_tokenizer_matches(
    inputs: Inputs, tmp_path: Path, native: bool, compatible: bool
) -> None:
    root = write_model(tmp_path / "draft", native=native, split=True)
    if not compatible:
        (root / "tokenizer.json").write_text("{}")
    (draft,) = discover_import((root,)).scan.variants

    plan = tabbyapi.resolve(inputs, (("draft", True),), draft=draft, host_bytes=32 << 30)

    if compatible:
        expected = Outcome.COMPATIBLE if native else Outcome.PREPARATION_REQUIRED
        assert plan.assessment.compatibility.outcome == expected
        assert tuple(step.role for step in plan.conversions) == (() if native else ("draft",))
    else:
        assert plan.assessment.compatibility.blockers
        assert not plan.conversions


def test_conversion_changes_key_when_an_unhashed_draft_weight_changes(
    inputs: Inputs, source: Variant
) -> None:
    files = tuple(
        replace(file, sha256="") if file.name.endswith(".safetensors") else file
        for file in source.files
    )
    before = replace(source, files=files)
    after = replace(
        source,
        files=tuple(
            replace(file, changed_ns=file.changed_ns + 1) if not file.sha256 else file
            for file in files
        ),
    )
    settings = (("draft_bits", 4),)

    initial = tabbyapi.conversion(inputs.bundle, before, "draft", settings)
    updated = tabbyapi.conversion(inputs.bundle, after, "draft", settings)

    assert initial.key != updated.key


def test_resolve_ignores_draft_when_disabled(inputs: Inputs, source: Variant) -> None:
    assert tabbyapi.resolve(inputs, draft=source) == tabbyapi.resolve(inputs)


def test_resolve_requires_compatible_draft_and_tokenizer_before_conversion(
    inputs: Inputs, tmp_path: Path
) -> None:
    missing = tabbyapi.resolve(inputs, (("draft", True),))
    assert missing.assessment.compatibility.outcome == Outcome.UNKNOWN
    assert not missing.conversions
    incompatible = write_model(tmp_path / "other", architecture="llama", native=False)
    tokenizer = write_model(tmp_path / "tokens", native=False)
    (tokenizer / "tokenizer.json").write_text("{}")
    incomplete = write_model(tmp_path / "bad", native=False, omit="model.norm.weight")
    wrong = write_model(tmp_path / "wrong", native=False, wrong_shape="lm_head.weight")
    for path in (incompatible, tokenizer, incomplete, wrong):
        (variant,) = inspect_local(path).variants

        plan = tabbyapi.resolve(inputs, (("draft", True),), draft=variant, host_bytes=32 << 30)

        assert plan.assessment.compatibility.blockers
        assert plan.assessment.estimate.fit == Fit.UNKNOWN
        assert not plan.conversions


def test_resolve_uses_native_draft_without_conversion(inputs: Inputs, tmp_path: Path) -> None:
    (native,) = inspect_local(write_model(tmp_path / "draft", bits=3)).variants

    plan = tabbyapi.resolve(inputs, (("draft", True),), draft=native)

    assert plan.assessment.compatibility.outcome == Outcome.COMPATIBLE
    assert not plan.conversions
    assert plan.argv[5] == "draft"
    assert tabbyapi.valid_command(plan.argv)
    assert any(a.component == "draft" and a.bytes for a in plan.assessment.estimate.allocations)


def test_conversion_binds_only_sources_bundle_and_conversion_settings(
    inputs: Inputs, source: Variant
) -> None:
    plan = tabbyapi.resolve(inputs, (("draft", True), ("draft_bits", 5)), draft=source)

    (step,) = plan.conversions
    assert step.role == "draft"
    assert step.files == source.files
    assert step.outputs == ("draft",)
    assert step.settings == (("draft_bits", 5),)
    assert step.argv == (
        "/runtime/convert",
        "--model",
        "/model",
        "--output",
        "/output",
        "tabbyapi",
        "draft",
        "5",
    )
    assert tabbyapi.valid_command(step.argv)
    assert not tabbyapi.valid_command((*step.argv[:-1], "--trust-remote-code"))
    assert not tabbyapi.valid_command((*step.argv[:4], "/tmp", *step.argv[5:]))
    assert step.size > 0
    assert step.scratch > 0
    assert plan.assessment.estimate.peak_disk == step.size + step.scratch
    assert step == tabbyapi.conversion(inputs.bundle, source, "draft", step.settings)
    other = tabbyapi.resolve(inputs, (("draft", True), ("context", 8192)), draft=source)
    assert other.conversions[0].key != step.key
    changed = (("context", 8192), ("draft", True), ("draft_bits", 5))
    assert tabbyapi.resolve(inputs, changed, draft=source).conversions == (step,)
    with pytest.raises(Problem):
        tabbyapi.conversion(inputs.bundle, inputs.variant, "draft", step.settings)
    with pytest.raises(Problem):
        tabbyapi.conversion(inputs.bundle, source, "model", step.settings)


def test_verify_outputs_accepts_only_complete_matching_native_draft(
    inputs: Inputs, source: Variant, tmp_path: Path
) -> None:
    step = tabbyapi.conversion(inputs.bundle, source, "draft", (("draft_bits", 4),))
    root = tmp_path / "output"
    root.mkdir()
    folder = write_model(root / "draft", split=True)

    tabbyapi.verify_outputs(step, root)

    (folder / "model-00001-of-00002.safetensors").unlink()
    with pytest.raises(Problem):
        tabbyapi.verify_outputs(step, root)


@pytest.mark.parametrize("issue", ["extra", "symlink", "hf", "bits", "architecture", "tokenizer"])
def test_verify_outputs_rejects_wrong_layout_and_unreviewed_files(
    inputs: Inputs, source: Variant, tmp_path: Path, issue: str
) -> None:
    step = tabbyapi.conversion(inputs.bundle, source, "draft", (("draft_bits", 4),))
    root = tmp_path / "output"
    root.mkdir()
    folder = write_model(
        root / "draft",
        bits=3 if issue == "bits" else 4,
        native=issue != "hf",
        architecture="llama" if issue == "architecture" else "qwen3",
    )
    if issue == "extra":
        (folder / "unreviewed.py").write_text("raise RuntimeError()")
    if issue == "tokenizer":
        (folder / "tokenizer.json").write_text("{}")
    if issue == "symlink":
        (folder / "tokenizer.json").unlink()
        (folder / "tokenizer.json").symlink_to(tmp_path / "model/tokenizer.json")

    with pytest.raises(Problem):
        tabbyapi.verify_outputs(step, root)
