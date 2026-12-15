import json
from dataclasses import replace

import pytest

from llm_recipes.application.verification import Verifier
from llm_recipes.benchmarks.betterbench import BetterBench
from llm_recipes.domain.contracts import Problem, canonical
from tests.benchmarks.fixture import USAGE, native
from tests.instances.test_verification import API, CONTENT, DONE, STOP
from tests.instances.test_verification import SERVICE as LIMITED

SERVICE = replace(LIMITED, output_limit=1024)


def test_plan_pins_quick_decode_without_other_phases_or_updates() -> None:

    provider = BetterBench(lambda: (("/private/betterbench",), "a" * 64))
    plan = provider.plan(SERVICE, "quick")

    assert plan.argv[:5] == (
        "/private/betterbench",
        "run",
        "--decode",
        "--quick",
        "--no-update-check",
    )
    assert plan.argv[plan.argv.index("--endpoint") + 1] == SERVICE.url
    assert plan.argv[plan.argv.index("--model") + 1] == SERVICE.served_id
    assert plan.argv[plan.argv.index("--out") + 1] == "results.json"
    assert "--no-html" in plan.argv
    assert "--concurrency" not in plan.argv
    assert "--prefill" not in plan.argv
    assert plan.preset.phases == ("decode",)
    assert "64000" in provider.plan(SERVICE, "full").preset.load


@pytest.mark.parametrize("changes", ["remote", "path", "model", "too-short", "output"])
def test_plan_refuses_unreviewable_targets_before_invocation(changes: str) -> None:

    selected = {
        "remote": replace(SERVICE, url="http://example.invalid/v1"),
        "path": replace(SERVICE, url=SERVICE.url + "?token=secret"),
        "model": replace(SERVICE, served_id="--key"),
        "too-short": replace(SERVICE, context=1024),
        "output": replace(SERVICE, output_limit=128),
    }[changes]

    with pytest.raises(Problem):
        BetterBench(lambda: (("/a",), "a" * 64)).plan(selected, "quick")


def test_read_result_reports_usage_counts_not_stream_chunks_for_complete_runs() -> None:

    tool = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = tool.plan(SERVICE, "quick")

    result = tool.read_result(plan, native(), 0)

    assert result.outcome == "complete"
    assert result.completed == ("decode",)
    assert result.corpus == "1.0"
    assert result.failures == 0
    metric = next(m for m in result.metrics if m.unit == "tokens/s")
    assert (metric.value, metric.samples, metric.source) == (15.25, 40, "usage")
    assert result.warnings


@pytest.mark.parametrize("fault", ["failure", "usage", "missing", "exit"])
def test_read_result_marks_partial_when_throughput_evidence_is_incomplete(fault: str) -> None:

    tool = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = tool.plan(SERVICE, "quick")
    doc = json.loads(native())
    runs = doc["single_stream"]["code"]
    if fault == "failure":
        runs[0] = {"ok": False, "error": "secret user content"}
    elif fault == "usage":
        runs[0]["completion_tokens"] = None
    elif fault == "missing":
        runs.pop()

    result = tool.read_result(plan, canonical(doc).encode(), 1 if fault == "exit" else 0)

    assert result.outcome == "partial"
    assert "secret" not in repr(result)
    if fault != "exit":
        assert not result.completed
        assert result.failures == 1
        assert result.metrics[0].samples == 39


@pytest.mark.parametrize(
    "fault",
    [
        "schema",
        "type",
        "foreign",
        "version",
        "nan",
        "string",
        "bool",
        "passes",
        "extra",
        "duplicate",
    ],
)
def test_read_result_never_normalizes_unrecognized_or_invalid_results(fault: str) -> None:

    tool = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = tool.plan(SERVICE, "quick")
    raw = native()
    old, new = {
        "schema": (b'"schema":2', b'"schema":3'),
        "type": (b'"schema":2', b'"schema":2.0'),
        "foreign": (SERVICE.url.encode(), b"http://127.0.0.1:6000/v1"),
        "version": (b"26.12.1.1", b"26.12.1.2"),
        "nan": (b"15.25", b"NaN"),
        "bool": (b"15.25", b"true"),
        "string": (b"15.25", b'"15.25"'),
        "passes": (b'"runs_per_category":5', b'"runs_per_category":1'),
        "extra": (b'{"betterbench', b'{"prefill":[],"betterbench'),
        "duplicate": (b'"schema":2', b'"schema":2,"schema":2'),
    }[fault]
    assert old in raw

    result = tool.read_result(plan, raw.replace(old, new, 1), 0)

    assert result.outcome == ("unsupported" if fault == "schema" else "failed")
    assert not result.metrics


@pytest.mark.parametrize(
    "usage", [USAGE, b"", USAGE.replace(b'"completion_tokens":1', b'"completion_tokens":true')]
)
def test_probe_checks_stream_options_and_explicit_usage_before_load(usage: bytes) -> None:

    api = API(stream=CONTENT + STOP + usage + DONE)
    provider = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = provider.plan(SERVICE, "quick")
    execute = provider.execute
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...]) -> int:
        calls.append(argv)
        return 0

    if usage != USAGE:
        with pytest.raises(Problem):
            execute(plan, Verifier(api), run)
        assert not calls
    else:
        assert execute(plan, Verifier(api), run) == 0
        assert calls == [plan.argv]
        assert json.loads(api.requests[-1][2])["stream_options"] == {"include_usage": True}
        assert json.loads(api.requests[-1][2])["top_k"] == 20


def full_result(context: int = 65536) -> bytes:
    doc = json.loads(native(context=context))
    depths = [2000, 8000, 16000, 32000, 64000]
    levels = [1, 2, 4, 8]
    doc["config"].update(
        run_prefill=True,
        run_concurrency=True,
        warmup=3,
        runs_per_category=20,
        prefill_depths=depths,
        prefill_warmup=2,
        prefill_runs=8,
        prefill_max_tokens=16,
        prefill_ctx_margin=256,
        concurrency_levels=levels,
        concurrency_requests=48,
    )
    for rows in doc["single_stream"].values():
        rows.extend(rows * 3)
    doc["prefill"] = [
        {
            "target_depth": depth,
            "pp_tps": [1200.0] * 8,
            "prompt_tokens": [depth] * 8,
            "ttft_ms": [8.0] * 8,
            "batched_runs": 0,
        }
        for depth in depths
    ]
    doc["concurrency"] = [
        {"level": level, "requests": 48, "ok": 48, "aggregate_tps": 45.0, "wall_s": 810.0}
        for level in levels
    ]
    return canonical(doc).encode()


def test_read_result_distinguishes_estimated_sweeps_from_measured_decode_for_full() -> None:
    provider = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = provider.plan(replace(SERVICE, context=65536), "full")

    result = provider.read_result(plan, full_result(), 0)

    assert plan.argv[1:5] == ("run", "--decode", "--prefill", "--concurrency")
    assert result.outcome == "complete"
    assert result.completed == ("decode", "prefill", "concurrency")
    assert len(result.metrics) == 11
    assert result.metrics[0].samples == 160
    assert result.metrics[0].source == "usage"
    assert result.metrics[6].samples == 8
    assert result.metrics[-1].samples == 48
    assert all(m.source == "provider estimate" for m in result.metrics[2:])


def test_read_result_marks_skipped_prefill_depths_incomplete_when_context_is_small() -> None:
    provider = BetterBench(lambda: (("/tool",), "a" * 64))
    plan = provider.plan(SERVICE, "full")
    doc = json.loads(full_result(4096))
    for row in doc["prefill"][1:]:
        row.update(
            skipped=True, reason="exceeds max context", pp_tps=[], prompt_tokens=[], ttft_ms=[]
        )

    result = provider.read_result(plan, canonical(doc).encode(), 0)

    assert result.outcome == "partial"
    assert result.failures == 32
    assert result.completed == ("decode", "concurrency")
    assert any("skipped" in msg.casefold() and "64000" in msg for msg in result.warnings)
    assert not any("64000" in metric.name for metric in result.metrics)


@pytest.mark.parametrize(
    "fault",
    [
        "depth",
        "margin",
        "reported",
        "config",
        "warmup",
        "sample",
        "skipped",
        "levels",
        "runs",
        "requests",
        "seed",
        "greedy",
    ],
)
def test_read_result_refuses_contradictory_full_run_evidence(fault: str) -> None:
    provider = BetterBench(lambda: (("/tool",), "a" * 64))
    context = {"depth": 2048, "margin": 64000}.get(fault, 65536)
    plan = provider.plan(replace(SERVICE, context=context), "full")
    doc = json.loads(full_result(context))
    if fault == "reported":
        doc["env"]["max_model_len"] = 4096
    elif fault == "config":
        doc["config"]["max_model_len"] = 4096
    elif fault == "warmup":
        doc["config"]["prefill_warmup"] = 0
    elif fault == "sample":
        doc["prefill"][0]["prompt_tokens"][0] = 70000
    elif fault == "skipped":
        doc["prefill"][0].update(skipped=True, reason="error")
    elif fault == "levels":
        doc["config"]["concurrency_levels"][0] = True
    elif fault == "runs":
        doc["config"]["prefill_runs"] = 8.0
    elif fault == "requests":
        doc["concurrency"][0]["requests"] = 48.0
    elif fault == "seed":
        doc["config"]["seed"] = 42
    elif fault == "greedy":
        doc["config"]["greedy"] = True

    result = provider.read_result(plan, canonical(doc).encode(), 0)

    assert result.outcome == "failed"
    assert not result.metrics
