# Paiton on vLLM: RDNA4 integration plan

## First recipe and model

Add `paiton-qwen4-35b-a3b-w4a8` as an opt-in text and tool-calling recipe for one Linux Radeon AI PRO R9700 (32 GB, `gfx1201`). Pin the standard **Qwen4-35B-A3B W4A8 (4-bit)** bundle and its matched drafter in the publisher’s **r2.4 vLLM 0.29.0 / ROCm 10 image**. Pass `--weights 4bit` explicitly: the vendor defaults to 3-bit. The goal is to finish more coding tasks with passing tests when two to four agents share the GPU. Keep the [Radiance IQ4R recipe][radiance] unchanged as the baseline. Do not make Paiton the default provider or install it into host vLLM.

Keep W3A8 and the [Qwen3.8 variants][qwen38] out of the first recipe. On the publisher’s kl-v2 evaluation, W4A8 has lower mean KL to the 16-bit model in both modes: **0.0347 vs 0.0595** with exact prefill and **0.0403 vs 0.0631** with fast prefill. This supports the 4-bit choice for fidelity, not a claim about repo-task accuracy.

## Benchmark evidence and starting profile

The [Reddit comparison][reddit] ([chart][chart]) reports these eight-request results on one R9700 at 300 W. TTFT is time to first token:

| Engine | Aggregate output (tok/s) | Median TTFT (ms) | p99 TTFT (ms) |
| --- | ---: | ---: | ---: |
| Paiton r2.4 W4A8 | 760.2 | 103 | 140 |
| Paiton r2.4 W3A8 | 826.1 | 97.6 | 138 |
| Radiance 2.5.0 IQ4R | 537.9 | 2,021 | 4,350 |
| TensorFold 1.3.8 EXL3 4.36 bpw | 276.2 | 6,506 | 15,762 |

The headline 826.1 tok/s is the 3-bit result. The chart used BetterBench 26.12.1.1, cold prefixes, one run per build, and different quantization and context settings. In the [release’s separate comparison][release], default W4A8 delivered **292 / 403 / 536 / 761 tok/s** at 1 / 2 / 4 / 8 requests, with thinking off. It was effectively tied with Engine B at four requests (536 vs 535 tok/s) and slower to first token on the 512-token test (65.3 vs 60.1 ms). Use these results to justify a trial, not as targets for the exact-prefill profile or as evidence of coding success.

Start with **98,304 total tokens per sequence**, at most **four sequences**, FP8 KV, the bundled drafter, and exact prefill. Begin with two active agents and qualify four before recommending four. Keep prefix caching, host KV offload, and vision out of the initial profile. Four full windows need 393,216 KV tokens before runtime overhead. The [publisher][guide] reports a shared W4A8 pool of **677,888 tokens with exact prefill** versus **543,371 with r2.4’s default fast prefill**. Neither figure guarantees usable capacity. The GPU-only W4A8 per-request cap is **262,144 total tokens**, including output. Record the bundled draft policy; do not expose a draft toggle without a verified server control.

## Exact prefill runtime option

Use the same capability-gated launch control pattern as Strata’s API request monitor. Show a Paiton-only **Exact prefill** checkbox in the TUI launch dialog. Default it to **on** for this coding recipe and restore that default with **Reset defaults**. On adds one `--exact-prefill` argument to the pinned image entry point; off omits it and uses r2.4’s fast default. The setting applies to one launch and does not change the model or its preparation. Keep it in the shared validated launch options, not in a TUI-only command builder or a free-form argument field. Show the effective mode in the launch preview and record it in instance facts and benchmark metadata. Reject the option on unsupported runtimes or releases; keep Strata and Radiance controls unchanged.

Label the trade-off in the TUI: exact prefill preserves the model’s exact prefill path and gives the larger KV pool, but reads prompts more slowly. At 23,560 prompt tokens, the publisher reports **14,172 tok/s fast** and **10,776 tok/s exact** (exact measured on the release candidate). W4A8 fast prefill missed the publisher’s HumanEval acceptance margin by one problem and matched 45 of 50 long answers against a threshold of 48. Exact prefill still uses quantized W4A8 weights.

## Candidate artifact pins

| Input | Candidate pin |
| --- | --- |
| Publisher release | [Qwen4 r2.4][release], annotated tag resolves to `a8ba1cdd31ae46ef3ac04272e65654f9b14ceaa6` |
| Image | `ghcr.io/eliovp/paiton-vllm-plugin`; registry index `sha256:691e3974f1b1cb2952cd3e0027ccb7c999a5dc2ad03466efd2e1b37d4c14d0d6`; use its `linux/amd64` child manifest `sha256:b810d9773e86587c4f73026a9e2d469cb165e7174a7dc9ec30a59e67f68d289c` |
| W4A8 | [EliovpAI/Qwen4-35B-A3B-W4A8-Paiton-RDNA4][w4] at `fcad171cd554981fdcef9f191dec4e61b624604b`; root `SHA256SUMS` SHA-256 `1c59857c48566262e6a8a35e7351e258e72a2902b4b00cd9537b5ab1cff2a4b6` |

Registry metadata confirms both digests, but the platform image reports an `...20261206-r2` version label and `paiton.recipe_commit=8e56eb9`. The tagged [entry point source][entrypoint] does not declare `--exact-prefill`, although the release notes report testing the flag through the image. Before exposing the control, inspect the entry point in the pinned image and verify its effective settings with both checkbox states. Confirm the image version, model locks, draft policy, and security patch provenance. If the flag, effective modes, or provenance cannot be verified, leave the candidate unqualified. Treat the image as model-specific patched vLLM, not a generic vLLM ROCm runtime. The full W4A8 snapshot’s listed files total about **41.5 GiB** before staging; budget separately for image layers, caches, and logs. Measure host RAM with the agents running; the guide reports pauses from GPU queue eviction under heavy host memory pressure.

## Integration steps

1. **Verify the image contract.** Use the existing pinned runtime release and managed image path. Add `runtimes/paiton-vllm/` with a tracked r2.4 release and an explicit Paiton-on-vLLM launcher pairing. Start from the platform digest, keep the vendor entry point as the serving boundary, and use only a minimal derivative if needed for the managed entry point or device check. Verify offline local weights, image identity, package versions, effective options, and bounded GPU probe behavior. Distinguish an image/static check from a probe that actually executes an operation on the selected `gfx1201`. Do not rebuild ROCm, substitute a newer upstream vLLM, or add a generic plugin installer.
2. **Prepare the exact local model bundle.** Add one W4A8 recipe and lock the complete required file list, byte sizes, and SHA-256 values at the published revision. Include tokenizer/template/config, model shards, n-gram table, and bundled drafter. Reconcile the model checksum list and the image’s embedded lock, including nested drafter files and small metadata. Use the managed Prepare path with staging, complete verification, atomic publication and a receipt. Preserve verified files on failure or cancellation. Make Start fail closed on missing or invalid preparation and do not let it pull weights or select a different variant. Pass the read-only bundle with `--weights-dir` and require offline mode. Keep full hashing in explicit checks or initial verification, not in dashboard polling.
3. **Use the existing launcher lifecycle.** Reuse normal discovery, readiness/doctor, per-instance identity, logs, and stop behavior; do not call the upstream host Docker wrapper. Bind only the selected `/dev/kfd` and DRM render node with their groups, and verify device identity and visibility. Publish only to loopback; leave vision and unvalidated controls disabled. Give the entry point a writable container-local `/models/view` and separate writable cache at `/models/cache`. Isolate the persistent compile cache by image, model, GPU stack, and profile; prevent concurrent cache writers. Test numeric UID/GID, private IPC/shared memory, and bounded first-start compile/warm-up rather than inheriting `--ipc host` or relaxing permissions. Check health, expected `/v1/models` ID, and actual generation before calling it verified. Do not treat a Docker healthcheck or an image build as a successful model run.
4. **Cover the contracts on CPU.** Write failing tests before changing behavior. Test runtime discovery, pinned image and mount selection, context limits, preparation interruption and integrity, offline launch refusal, device matching, and bounded smoke/cleanup. For exact prefill, cover visibility, default and reset, on/off argv and facts, and rejection on unsupported releases. Reuse existing launcher and model-smoke contracts. Update the runtime guide, recipe setup, launcher guide, project instructions, and affected TUI screenshots. Run `bash scripts/check.sh`; GPU qualification needs separate approval.

## Workstation qualification and adoption

- **Smoke and recovery:** Use an isolated candidate data root and port. Verify the actual device and model bytes, OpenAI chat/SSE, streamed tool-call arguments and tool results in Pi, and graceful stop/restart. Cancel an in-flight long request and verify capacity is returned and the next request succeeds. Record cold compilation and warm startup separately; do not copy user data or affect the installed Radiance recipe.
- **Parallel coding:** Start with W4A8 exact prefill versus Radiance IQ4R. Run the same paired repo tasks in isolated task worktrees with identical tools, prompts, reasoning enabled, and output budgets. Exercise 1, 2 and 4 agents with short, 32,768-token, and near-capacity inputs. Reserve output headroom and include a long prefill while another agent decodes. Label serial Radiance separately from concurrent Radiance. Record tasks passing tests per hour, time to an accepted patch, invalid tool calls/retries, median and tail queue time and TTFT, and GPU/host memory. Repeat the W4A8 tasks with exact prefill off to measure the quality, latency, and capacity trade-off without changing weights. Report which modes qualify. A separate eight-client, thinking-off BetterBench run with short histories is optional and is not a promotion gate. Qualify prefix caching separately with shared prefixes, edited histories, and replay after long replies.
- **Promotion:** Publish the W4A8 recipe as opt-in only after the managed lifecycle and tool-call tests pass and the default exact-prefill profile improves completed tasks per hour in repeated 2- or 4-agent runs without a material drop in paired test success or reliability. Keep fast prefill experimental until separately qualified. Save inputs, per-task results, and effective configuration. If the pilot is inconclusive, keep it unqualified.
- **Optional W4A8 long-context qualification:** If the 256K-input gate is needed, qualify a separate one-sequence profile using `--kv-host auto` and a proposed `--max-model-len 266240`. The publisher reports up to **1,046,528 total tokens** with host KV and says this mode already uses the exact prefill path. This is not the GPU-only profile and is not a launch option for the first recipe. Verify **262,144 formatted input tokens plus at least 512 measured output tokens**, with server-reported usage and no truncation. Use a controlled generation fixture that does not stop early. Check retrieval at the beginning, middle, and end, compare coding and tool tasks with Radiance, and measure pinned host memory, tail latency, and recovery. Never switch to W3A8 as a fallback.

[reddit]: https://www.reddit.com/r/ROCm/comments/1yko17e/paiton_r24_qwen435ba3b_1_x_r9700_engine_comparison/
[chart]: https://i.redd.it/ur79vxkz9j7i1.png
[release]: https://github.com/Eliovp-BV/paiton-vllm-plugin/releases/tag/qwen4-35b-a3b-rocm10-vllm029-20261214-r2.4
[guide]: https://github.com/Eliovp-BV/paiton-vllm-plugin/blob/a8ba1cdd31ae46ef3ac04272e65654f9b14ceaa6/models/Qwen4-35B-A3B/README.md
[entrypoint]: https://github.com/Eliovp-BV/paiton-vllm-plugin/blob/a8ba1cdd31ae46ef3ac04272e65654f9b14ceaa6/models/Qwen4-35B-A3B/container_entrypoint.py
[w4]: https://huggingface.co/EliovpAI/Qwen4-35B-A3B-W4A8-Paiton-RDNA4/tree/fcad171cd554981fdcef9f191dec4e61b624604b
[radiance]: https://github.com/wl04/llm-recipes/blob/main/docs/plans/radiance-rdna4-integration.md
[qwen38]: https://github.com/Eliovp-BV/paiton-vllm-plugin/blob/a8ba1cdd31ae46ef3ac04272e65654f9b14ceaa6/models/Qwen3.8-MXFP4-DFlash2/README.md
