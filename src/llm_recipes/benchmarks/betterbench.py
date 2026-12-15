"""BetterBench CLI and schema 2 interface. No imports from the tool environment."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from statistics import median

from llm_recipes.application.benchmarking import (
    Descriptor,
    Dispatch,
    Evidence,
    Metric,
    Plan,
    Preset,
)
from llm_recipes.application.contracts import Connection
from llm_recipes.application.verification import Verifier, require_capabilities
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical
from llm_recipes.domain.json_input import document

_CATEGORIES = ("chat", "code", "file_edit", "json", "math", "prose", "reasoning", "summarization")
_DEPTHS = (2000, 8000, 16000, 32000, 64000)
_PREFILL_OUTPUT = 16
_PREFILL_MARGIN = 256
_LEVELS = (1, 2, 4, 8)
_SAMPLING: Options = (("temperature", 0.7), ("top_p", 0.95), ("top_k", 20))
_QUICK = Preset("quick", ("decode",), "8 categories, each 1 warmup + 5 passes; up to 900 tokens")
_FULL = Preset(
    "full",
    ("decode", "prefill", "concurrency"),
    f"8 categories, each 3 warmups + 20 passes; up to 900 tokens. Prefill depths {_DEPTHS} "
    f"(2 warmups + 8 each, skip over context); concurrency {_LEVELS}, 48 requests per level",
)
_TOOL = Descriptor("betterbench", "26.12.1.1", (_QUICK, _FULL))


def _require(condition: bool) -> None:
    if not condition:
        raise Problem(Reason.INVALID, "Unexpected BetterBench result")


def _number(value: object) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not 0 <= value < 1e30:
        raise Problem(Reason.INVALID, "Invalid benchmark value")
    return float(value)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise Problem(Reason.INVALID, "Missing benchmark fields")
    return value


def _array(value: object, maximum: int) -> list[object]:
    if not isinstance(value, list) or len(value) > maximum:
        raise Problem(Reason.INVALID, "Unexpected benchmark samples")
    return value


def _decode(raw: object, passes: int) -> tuple[list[Metric], int]:
    categories = _object(raw)
    _require(not categories.keys() - set(_CATEGORIES))
    rates, latency = [], []
    for name, rows in categories.items():
        for record in _array(rows, passes):
            row = _object(record)
            _require(type(row.get("ok")) is bool)
            if not row["ok"]:
                continue
            _require(row.get("category") == name and not row.get("error"))
            count = row.get("completion_tokens")
            if count is None or row.get("decode_tps") is None:
                continue
            _require(type(count) is int and 0 < count <= 900)
            rates.append(_number(row.get("decode_tps")))
            latency.append(_number(row.get("ttft_ms")))
    metrics = []
    if rates:
        metrics = [
            Metric("Median decode", median(rates), "tokens/s", len(rates), "usage"),
            Metric("Median time to first token", median(latency), "ms", len(latency), "clock"),
        ]
    return metrics, passes * len(_CATEGORIES) - len(rates)


def _sweep(raw: object, phase: str, context: int, warnings: list[str]) -> tuple[list[Metric], int]:
    prefill = phase == "prefill"
    targets = set(_DEPTHS if prefill else _LEVELS)
    expected = 8 if prefill else 48
    metrics = []
    failures = 0
    for value in _array(raw, len(targets)):
        row = _object(value)
        target = row.get("target_depth" if prefill else "level")
        if type(target) is not int or target not in targets:
            raise Problem(Reason.INVALID, "Invalid sweep level")
        targets.remove(target)
        if prefill:
            if row.get("skipped") is True:
                _require(isinstance(row.get("reason"), str) and bool(row["reason"]))
                _require(
                    all(
                        row.get(key, []) == []
                        for key in (
                            "pp_tps",
                            "prompt_tokens",
                            "ttft_ms",
                            "tokens_per_update",
                            "cached_tokens",
                        )
                    )
                )
                warnings.append(f"Skipped prefill depth {target}")
                failures += expected
                continue
            _require("skipped" not in row and target + _PREFILL_OUTPUT + _PREFILL_MARGIN <= context)
            prompts = _array(row.get("prompt_tokens"), expected)
            _require(all(type(n) is int and 0 < n <= context for n in prompts))
            samples = [_number(x) for x in _array(row.get("pp_tps"), expected)]
            _require(len(samples) <= len(prompts))
            count = len(samples)
            if count:
                metrics.append(
                    Metric(
                        f"Prefill {target}", median(samples), "tokens/s", count, "provider estimate"
                    )
                )
        else:
            passed = row.get("ok")
            if (
                type(passed) is not int
                or not 0 <= passed <= expected
                or type(row.get("requests")) is not int
                or row["requests"] != expected
            ):
                raise Problem(Reason.INVALID, "Invalid concurrency evidence")
            count = passed
            if count:
                metrics.append(
                    Metric(
                        f"Concurrency {target}",
                        _number(row.get("aggregate_tps")),
                        "tokens/s",
                        count,
                        "provider estimate",
                    )
                )
        failures += expected - count
    return metrics, failures + expected * len(targets)


def _read(plan: Plan, data: dict[str, object], code: int) -> Evidence:
    schema = data.get("schema")
    if type(schema) is not int or schema <= 0:
        raise Problem(Reason.INVALID, "Invalid schema")
    if schema != 2:
        return Evidence("unsupported", schema, warnings=("Unrecognized results schema",))
    _require(
        data.get("betterbench_version") == plan.version and data.get("corpus_version") == "1.0"
    )
    env = _object(data.get("env"))
    _require(env.get("model") == plan.service.served_id and env.get("endpoint") == plan.service.url)
    _require(type(env.get("max_model_len")) is int and env["max_model_len"] == plan.service.context)
    categories = _array(env.get("categories"), len(_CATEGORIES))
    _require(all(isinstance(c, str) for c in categories) and set(categories) == set(_CATEGORIES))
    config = _object(data.get("config"))
    full = plan.preset == _FULL
    passes = 20 if full else 5
    expected = dict(_SAMPLING)
    expected.update(
        max_model_len=plan.service.context,
        greedy=False,
        unique_nonce=True,
        seed=None,
        runs_per_category=passes,
        warmup=3 if full else 1,
        run_single_stream=True,
        run_prefill=full,
        run_concurrency=full,
    )
    if full:
        expected.update(
            prefill_runs=8,
            prefill_warmup=2,
            prefill_max_tokens=_PREFILL_OUTPUT,
            prefill_ctx_margin=_PREFILL_MARGIN,
            concurrency_requests=48,
        )
        _require(canonical(config.get("prefill_depths")) == canonical(_DEPTHS))
        _require(canonical(config.get("concurrency_levels")) == canonical(_LEVELS))
    for key, value in expected.items():
        _require(key in config and canonical(config[key]) == canonical(value))
    metrics, failures = _decode(data.get("single_stream", {}), passes)
    completed = [] if failures else ["decode"]
    warnings = ["Insufficient samples for reliable tail percentiles"]
    if full:
        for phase in ("prefill", "concurrency"):
            more, missing = _sweep(data.get(phase, []), phase, plan.service.context, warnings)
            failures += missing
            metrics.extend(more)
            if not missing:
                completed.append(phase)
        warnings.append("Sweep token counts cannot be independently attributed; estimates only")
    else:
        _require(not data.keys() & {"prefill", "concurrency"})
    if code:
        warnings.append("Benchmark process returned a nonzero status")
    if failures:
        warnings.append(
            f"{failures} failed, skipped or missing measurements, including missing usage"
        )
    outcome = "complete" if not failures and not code else "partial" if metrics else "failed"
    return Evidence(
        outcome, schema, "1.0", tuple(completed), tuple(metrics), failures, tuple(warnings)
    )


@dataclass(frozen=True, slots=True)
class BetterBench:
    inspect: Callable[[], tuple[tuple[str, ...], str]]

    def describe(self) -> Descriptor:
        return _TOOL

    def plan(self, service: Connection, preset: str) -> Plan:
        spec = next((p for p in _TOOL.presets if p.name == preset), None)
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", service.url)
        if (
            spec is None
            or not match
            or int(match[1]) > 65535
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", service.served_id)
            or service.context < 2048
            or (service.output_limit is not None and service.output_limit < 900)
        ):
            raise Problem(Reason.UNSUPPORTED, "Cannot run this preset on the selected endpoint")
        require_capabilities(service, ("streaming",))
        prefix, proof = self.inspect()
        extra = ("--quick",) if spec == _QUICK else ("--prefill", "--concurrency")
        argv = (
            *prefix,
            "run",
            "--decode",
            *extra,
            "--no-update-check",
            "--no-html",
            "--endpoint",
            service.url,
            "--model",
            service.served_id,
            "--max-model-len",
            str(service.context),
            "--out",
            "results.json",
            "--categories",
            *_CATEGORIES,
        )
        return Plan(
            _TOOL.name,
            _TOOL.version,
            spec,
            service,
            argv,
            proof,
            (*_SAMPLING, ("stream_usage", True), ("corpus", "1.0")),
        )

    def execute(self, plan: Plan, verifier: Verifier, run: Dispatch) -> int:
        if self.plan(plan.service, plan.preset.name) != plan:
            raise Problem(Reason.CHANGED, "Benchmark tool or settings changed")
        verifier.probe_stream(plan.service, _SAMPLING)
        return run(plan.argv)

    def read_result(self, plan: Plan, raw: bytes, code: int) -> Evidence:
        try:
            return _read(plan, document(raw, limit=16 << 20), code)
        except Problem:
            return Evidence("failed", warnings=("Invalid or mismatched native results",))
