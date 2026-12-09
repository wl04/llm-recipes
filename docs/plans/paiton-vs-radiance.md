# Paiton vs. Radiance on one R9700

**Recommendation:** Qualify Radiance first for the supported Qwen4-35B-A3B recipe. Keep Paiton r2.2 as a standalone trial for cold long prompts and for a 3-bit profile with more context headroom. The published evidence does not justify a second launcher integration yet. Radiance is the lower integration-risk choice, not a proven reliability winner.

## Performance evidence

The [Reddit embed][reddit] identifies three different results: 13K+ prefill, 410 tok/s on LocalMaxxing code, and a 499K context ceiling. The [r2.2 release][paiton] gives the settings and separates the measurements. Each engine serves Qwen4-35B-A3B on one Radeon AI PRO R9700, but the weights, drafters, and benchmark settings differ. The [Radiance plan](radiance-rdna4-integration.md) pins **stock 2.7.0** with StillDeadcode IQ4R-V4 + DFlash2. The public [Radiance comparison][rad-results] uses **2.5.0** with davetha IQ4R-V4 + DFlash2, both stock and patched. None of those results is a measurement of the planned recipe.

| Workload | Paiton r2.2 | Radiance 2.5.0 evidence |
| --- | --- | --- |
| Cold prefill, BetterBench, ~24K actual prompt tokens | 10,536 / 10,281 tok/s (3-bit / 4-bit, default); 13,285 / 13,106 with `--fast-prefill` | 9,681–9,708 tok/s stock; 9,695–9,749 patched |
| Cold long prefill | LocalMaxxing, 128,522 actual tokens: 10.59 / 10.57 s to first token with `--fast-prefill` | Separate patched probe: 104,690 actual tokens in 11.40 s. Different length and probe; do not compute a head-to-head speedup. |
| Fresh code decode | LocalMaxxing code-v1: 410.8 / 346.2 tok/s; BetterBench code: 368.6 / 366.5 tok/s | Custom new-code workload: 344 stock, 365 patched. BetterBench code, patched and thinking off: 365.8 tok/s. |
| Mixed decode, BetterBench, thinking off | 346.3 / 330.3 weighted tok/s | 336.6 weighted tok/s patched; no matched thinking-off stock run in that report |
| File edits | BetterBench: 405.4 / 345.2 tok/s | BetterBench, patched and thinking off: 357.4 tok/s. Custom copy-heavy edits: 458 stock, 625 patched. That is a different workload, not a direct win over Paiton. |

At ~24K, Paiton's 4-bit prefill is about **6% faster by default** or **35% faster with `--fast-prefill`** than the published stock Radiance numbers. This is a useful directional comparison (BetterBench 0.6.0 vs. 0.6.1), not a controlled result. The fast flag changes activations in prefill, changes model outputs, and reduces the reported 4-bit KV pool from 582,656 to 421,840 tokens. Combining it with `--prefix-cache` gives 12,244 tok/s at that depth on 4-bit, not 13,106. The headline 410.8 is 3-bit code-v1 decode—not general throughput; the same release reports 230.7 tok/s for one user in the 3-bit LocalMaxxing matrix baseline. The BetterBench results give no strong reason to switch for decode alone. For a coding agent, compare warm time to first token with prefix reuse as well as cold prefill; the planned Radiance qualification config disables checkpoints, so test a separate caching-enabled profile for that comparison.

## Robustness and fit

- **Context gate:** Paiton's documented single-request `--max-model-len` cap is **262,144 total on 4-bit** and **499,712 total on 3-bit** with the default fp8 cache. Stock r2.2 4-bit cannot meet the plan's 262,144 formatted input tokens plus actual generated output; raw KV pool capacity does not override the request cap. Paiton 3-bit can be configured for the gate, and the publisher scored the tail of a 493,712-token prompt for log-likelihood, but that is not a 256K streaming generation and retrieval test. Radiance 2.7.0 is configured in the plan for 266,240 total tokens, but has not passed the gate either.
- **Integration:** [Radiance 2.7.0][radiance] is a standalone C++/HIP server with a local `.rad`, native configuration checking, model inspection tools, and a documented RDNA4 image. [Paiton r2.2][p-guide] is a model-specific ROCm/vLLM 0.29 image with custom kernels and a bundled drafter. It has a published image digest, pinned model revisions, checksum checks, an offline mode and read-only local weights support. It also has compiler-cache and warm-up behavior to operationalize: changing the context or KV settings can add a reported 5–6 minutes of compilation on a cold start and produce a smaller initial cache. A vLLM API surface alone does not qualify the plugin's kernel, cache, or serving behavior.
- **Runtime behavior:** Paiton documents short requests waiting behind long prompt chunks, a 4-bit two-request throughput regression, and possible greedy-output divergence across draft, prefix and concurrency settings. The Radiance benchmark also reports greedy-output drift with adaptive drafting, and its patched results are from one machine. Neither supplies a matched soak test, failure rate, or recovery comparison. Both need checks for streamed tool calls in Pi, long-request interruption and recovery, cold and warm restarts, and GPU/host memory peaks. Do not compare the vendors' KL values as if they used the same harness, prompts, and cache settings.

## When to reconsider Paiton

Start with the pinned r2.2 **3-bit** image and standard weights, text only, one sequence, `--max-model-len 266240`, and no fast-prefill or prefix-cache flags. Compare it with the planned stock Radiance pin on the same R9700; record the exact image, weights, cache/draft configuration, power cap and formatted token counts. Qualify 262,144 formatted inputs plus at least 512 actual output tokens and exact sentinel recovery near the beginning, middle and end. Measure cold and warm time to first token at 32K, 128K and 256K, sustained decode, memory and restart behavior. Then test prefix caching and fast prefill separately, and together, checking Pi tool-call streaming and task quality. Try Paiton 4-bit only in the shorter-context comparison. Add a recipe only if the trial shows a material wall-clock or usable-context advantage for the intended workload without sacrificing the acceptance checks.

No engines, containers, or model weights were run for this comparison.

[reddit]: https://embed.reddit.com/r/ROCm/comments/1ygqkp3/
[paiton]: https://github.com/Eliovp-BV/paiton-vllm-plugin/releases/tag/qwen4-35b-a3b-rocm10-vllm029-20261209-r2.2
[p-guide]: https://github.com/Eliovp-BV/paiton-vllm-plugin/blob/qwen4-35b-a3b-rocm10-vllm029-20261209-r2.2/models/Qwen4-35B-A3B/README.md
[radiance]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.7.0
[rad-results]: https://github.com/Spizzerp/qwen4-35b-a3b-r9700-radiance/blob/f084ae60e6f647487465dc96fa483ebe1ee1ae0e/docs/RESULTS.md
