import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.tabbyapi import resolve
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .fixture import write_model


@pytest.mark.parametrize("damage", ["truncated", "wrong_index", "duplicate_tensor"])
def test_inspect_local_refuses_corrupt_draft_shards_before_gpu_planning(
    tmp_path: Path, damage: str
) -> None:
    folder = write_model(tmp_path / "source", native=False, split=True)
    first, last = sorted(folder.glob("*.safetensors"))
    if damage == "truncated":
        first.write_bytes(first.read_bytes()[:-1])
    elif damage == "wrong_index":
        index = folder / "model.safetensors.index.json"
        mapping = json.loads(index.read_bytes())
        mapping["weight_map"]["model.embed_tokens.weight"] = last.name
        index.write_text(json.dumps(mapping))
    else:
        last.write_bytes(first.read_bytes())

    with pytest.raises(Problem):
        inspect_local(folder)


@pytest.mark.parametrize("issue", ["source", "tokenizer", "dtype", "bits", "method", "head"])
def test_resolve_refuses_invalid_target_even_with_valid_draft_source(
    tmp_path: Path, inputs: Inputs, issue: str
) -> None:
    (draft,) = inspect_local(write_model(tmp_path / "draft", native=False)).variants
    folder = write_model(
        tmp_path / "target",
        native=issue != "source",
        omit="lm_head.trellis" if issue == "head" else "",
    )
    if issue == "tokenizer":
        (folder / "tokenizer.json").unlink()
    elif issue == "dtype":
        weight = folder / "model.safetensors"
        weight.write_bytes(weight.read_bytes().replace(b'"I16"', b'"F16"', 1))
    elif issue in {"bits", "method"}:
        config = folder / "config.json"
        facts = json.loads(config.read_bytes())
        facts["quantization_config"] = {
            "quant_method": "awq" if issue == "method" else "exl3",
            "bits": 3 if issue == "bits" else 4,
        }
        config.write_text(json.dumps(facts))
    (target,) = inspect_local(folder).variants

    plan = resolve(replace(inputs, variant=target), (("draft", True),), draft=draft)

    assert plan.assessment.compatibility.outcome == Outcome.UNSUPPORTED
    assert plan.assessment.compatibility.blockers
    assert not plan.conversions
