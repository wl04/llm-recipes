# 008 · 2026-12-07 — Baseline

<!-- BEGIN GENERATED RUN CONFIGURATION -->

## Run configuration

| Setting | Value |
|---|---|
| Runtime | Strata 0.1.75.0 (v0.2.28) |
| GPU stack | ROCm 10.2.0 · Radeon AI PRO R9700 (gfx1201) · 32 GiB VRAM |
| Model | Qwen3.8-Flash-Next UD-IQ3_XXS · Strata |
| Context and cache | 131,072 tokens · INT8 KV |
| Drafting and vision | MTP · 4 draft tokens · CPU vision · 1,024 image tokens |
| Thinking | Off |

<!-- END GENERATED RUN CONFIGURATION -->

<!-- BEGIN GENERATED RESULTS -->

## Baseline results

Suite v3 · run complete · model `qwen3.8-flash-next-ud-iq3_xxs` · configured context 131,072 tokens

### Performance at a glance

| Case | Status | OK / tried | Input | Output | Cached input | First output (s) | First visible text (s) | Decode (tok/s) |
|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5/5 | 8,111 | 1,024 | 0 | 3.00 (2.90 to 3.03) | 3.00 (2.90 to 3.03) | 94.73 (92.91 to 98.13) |
| context-120k | ok | 2/2 | 119,492 | 1,024 | 0 | 36.51 (36.25 to 36.77) | 36.51 (36.25 to 36.77) | 85.98 (85.24 to 86.72) |
| context-64k | ok | 1/1 | 65,187 | 1,024 | 0 | 20.87 | 20.87 | 93.36 |
| conversation-64k-replay | ok | 1/1 | 65,187 | 1,024 | 65,180 | 0.070 | 0.070 | 90.86 |
| conversation-64k-followup | ok | 2/2 | 65,222 | 256 | 65,180 | 0.318 (0.286 to 0.349) | 0.318 (0.286 to 0.349) | 84.45 (83.70 to 85.20) |

### Functional checks

| Check | Status | Details |
|---|---|---|
| text | pass | 491 characters |
| tools | pass | forced call and fixed result handled |
| vision | pass | identity 2/2, detail 7/7 |

### Boot state

| Measurement | Value |
|---|---|
| Uptime | 1 h 15 min |
| RAM used / total (GiB) | 4.2 / 59.2 |
| Swap used / total (GiB) | 0.7 / 8.0 |
| GPU busy (%) | 6 |
| VRAM used / total (GiB) | 0.3 / 31.9 |
| GPU power (W) | 23.00 |
| GPU temperature (°C) | 33 |

- GPU is 6% busy at start

Warmup: 3 requests, converged, 3.04 s.

### Cases

| Case | Status | Runs | Input tokens | Output tokens | Cached input | First output / visible (s) | Prefill (tok/s) | Decode (tok/s) | Draft acceptance | Finish |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5 | 8,111 | 1,024 | 0 | 3.00 / 3.00 | 2,744.71 | 94.73 | 63.3% | length (4), stop (1) |
| sustained-lru-cache | ok | 1 | 65 | 2,048 | 0 | 0.450 / 0.450 | 150.81 | 113.63 | 77.5% | length |
| sustained-tokenizer | ok | 1 | 62 | 2,048 | 0 | 0.472 / 0.472 | 136.87 | 116.05 | 76.3% | length |
| sustained-event-store | ok | 1 | 57 | 2,048 | 0 | 0.476 / 0.476 | 125.27 | 120.22 | 82.1% | length |
| context-32k | ok | 1 | 32,538 | 1,024 | 0 | 10.68 / 10.68 | 3,057.22 | 91.12 | 64.8% | length |
| context-64k | ok | 1 | 65,187 | 1,024 | 0 | 20.87 / 20.87 | 3,130.08 | 93.36 | 67.3% | length |
| conversation-64k-replay | ok | 1 | 65,187 | 1,024 | 65,180 | 0.070 / 0.070 | 175 | 90.86 | 62.6% | length |
| conversation-64k-followup | ok | 2 | 65,222 | 256 | 65,180 | 0.318 / 0.318 | 145.08 | 84.45 | 61.7% | length |
| context-120k | ok | 2 | 119,492 | 1,024 | 0 | 36.51 / 36.51 | 3,278.92 | 85.98 | 60.6% | length |
| reasoning-medium | ok | 1 | 117 | 557 | 0 | 0.727 / 6.87 | 165.72 | 86.43 | 58.3% | stop |

- Noise floor, context-8k (5 runs): first output 4.1%, decode rate 5.5% (range over median).
- Noise floor, context-120k (2 runs): first output 1.4%, decode rate 1.7% (range over median).

### Resources

| Case | Server CPU (cores) | System CPU busy (%) | RAM peak / total (GiB) | VRAM peak / total (GiB) | GPU busy (%) | GPU power (W) | GPU temp (°C) | Swap in / out (pages) | Samples | Max sample gap (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | 6.93 | 44.24 | 45.4 / 59.2 | 31.5 / 31.9 | 96.43 | 243.56 | 58 | 18 / 146.68 | 68 | 1.00 |
| sustained-lru-cache | 8.49 | 54.63 | 45.3 / 59.2 | 31.5 / 31.9 | 97.75 | 245.74 | 60 | 426 / 0 | 18 | 1.00 |
| sustained-tokenizer | 8.50 | 54.31 | 45.2 / 59.2 | 31.5 / 31.9 | 98.01 | 247.48 | 61 | 10 / 0 | 18 | 1.00 |
| sustained-event-store | 8.40 | 53.79 | 45.2 / 59.2 | 31.5 / 31.9 | 97.63 | 249.69 | 63 | 9 / 0 | 18 | 1.00 |
| context-32k | 4.95 | 32.28 | 45.5 / 59.2 | 31.5 / 31.9 | 97.10 | 244.35 | 64 | 2 / 93.70 | 22 | 1.00 |
| context-64k | 3.74 | 25.23 | 45.6 / 59.2 | 31.5 / 31.9 | 91.73 | 231.46 | 65 | 18.38 / 545.21 | 32 | 1.00 |
| conversation-64k-replay | 8.43 | 53.37 | 45.9 / 59.2 | 31.5 / 31.9 | 98.58 | 248.56 | 65 | 0.572 / 0 | 11 | 1.00 |
| conversation-64k-followup | 8.06 | 51.53 | 45.8 / 59.2 | 31.5 / 31.9 | 98.58 | 250.84 | 66 | 0 / 0 | 7 | 1.00 |
| context-120k | 2.96 | 19.53 | 48.4 / 59.2 | 31.5 / 31.9 | 97.55 | 244.50 | 68 | 212 / 1,208.14 | 97 | 1.00 |
| reasoning-medium | 8.08 | 51.77 | 49.9 / 59.2 | 31.5 / 31.9 | 88.15 | 225.69 | 68 | 3.52 / 396.71 | 7 | 1.00 |

Decode is a client estimate: (output tokens - 1) / (last - first output). Prefill is reported by the engine and is empty when the server reports none.

<!-- END GENERATED RESULTS -->

---

[Recipe](../recipe.md) · [Configuration](configuration.md) · [Build and run](../setup.md) · [Profile YAML](profile.yaml) · [Results data](results.json)
