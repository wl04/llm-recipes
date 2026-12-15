# 002 · 2026-12-08 — Baseline

<!-- BEGIN GENERATED RUN CONFIGURATION -->

## Run configuration

| Setting | Value |
|---|---|
| Runtime | Strata 0.1.75.0 (v0.2.28) |
| GPU stack | ROCm 10.2.0 · Radeon AI PRO R9700 (gfx1201) · 32 GiB VRAM |
| Model | Qwen3.8-Flash-Next-UD-IQ4_XS |
| Context and cache | 131,072 tokens · INT8 KV |
| Drafting and vision | MTP · 4 draft tokens · CPU vision · 1,024 image tokens |
| Thinking | Off |

<!-- END GENERATED RUN CONFIGURATION -->

<!-- BEGIN GENERATED RESULTS -->

## Baseline results

Suite v3 · run complete · model `qwen3.8-flash-next-ud-iq4_xs` · configured context 131,072 tokens

### Performance at a glance

| Case | Status | OK / tried | Input | Output | Cached input | First output (s) | First visible text (s) | Decode (tok/s) |
|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5/5 | 8,111 | 1,024 | 0 | 2.94 (2.87 to 2.98) | 2.94 (2.87 to 2.98) | 89.92 (86.94 to 93.15) |
| context-120k | ok | 2/2 | 119,492 | 1,024 | 0 | 35.13 (35.12 to 35.14) | 35.13 (35.12 to 35.14) | 82.90 (82.82 to 82.98) |
| context-64k | ok | 1/1 | 65,187 | 1,024 | 0 | 19.32 | 19.32 | 90.16 |
| conversation-64k-replay | ok | 1/1 | 65,187 | 1,024 | 65,180 | 0.071 | 0.071 | 86.79 |
| conversation-64k-followup | ok | 2/2 | 65,222 | 256 | 65,180 | 0.341 (0.318 to 0.363) | 0.341 (0.318 to 0.363) | 81.07 (79.32 to 82.82) |

### Functional checks

| Check | Status | Details |
|---|---|---|
| text | pass | 500 characters |
| tools | pass | forced call and fixed result handled |
| vision | pass | identity 2/2, detail 7/7 |

### Boot state

| Measurement | Value |
|---|---|
| Uptime | 16 min |
| RAM used / total (GiB) | 2.7 / 59.2 |
| Swap used / total (GiB) | 0.0 / 8.0 |
| GPU busy (%) | 1 |
| VRAM used / total (GiB) | 0.2 / 31.9 |
| GPU power (W) | 8.00 |
| GPU temperature (°C) | 29 |

Warmup: 3 requests, converged, 3.32 s.

### Cases

| Case | Status | Runs | Input tokens | Output tokens | Cached input | First output / visible (s) | Prefill (tok/s) | Decode (tok/s) | Draft acceptance | Finish |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5 | 8,111 | 1,024 | 0 | 2.94 / 2.94 | 2,792.69 | 89.92 | 64.9% | length |
| sustained-lru-cache | ok | 1 | 65 | 2,048 | 0 | 0.536 / 0.536 | 126.46 | 108.54 | 80.7% | length |
| sustained-tokenizer | ok | 1 | 62 | 2,048 | 0 | 0.563 / 0.563 | 114.60 | 109.58 | 78.0% | length |
| sustained-event-store | ok | 1 | 57 | 2,048 | 0 | 0.519 / 0.519 | 114.92 | 105.34 | 79.2% | length |
| context-32k | ok | 1 | 32,538 | 1,024 | 0 | 10.39 / 10.39 | 3,141.04 | 87.69 | 66.1% | length |
| context-64k | ok | 1 | 65,187 | 1,024 | 0 | 19.32 / 19.32 | 3,382.47 | 90.16 | 69.3% | length |
| conversation-64k-replay | ok | 1 | 65,187 | 1,024 | 65,180 | 0.071 / 0.071 | 159.09 | 86.79 | 64.8% | length |
| conversation-64k-followup | ok | 2 | 65,222 | 256 | 65,180 | 0.341 / 0.341 | 135.48 | 81.07 | 61.1% | length |
| context-120k | ok | 2 | 119,492 | 1,024 | 0 | 35.13 / 35.13 | 3,407.83 | 82.90 | 62.4% | length |
| reasoning-medium | ok | 1 | 117 | 288 | 0 | 1.47 / 4.85 | 80.69 | 74.69 | 59.2% | stop |

- Noise floor, context-8k (5 runs): first output 4.0%, decode rate 6.9% (range over median).
- Noise floor, context-120k (2 runs): first output 0.0%, decode rate 0.2% (range over median).

### Resources

| Case | Server CPU (cores) | System CPU busy (%) | RAM peak / total (GiB) | VRAM peak / total (GiB) | GPU busy (%) | GPU power (W) | GPU temp (°C) | Swap in / out (pages) | Samples | Max sample gap (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | 7.03 | 43.64 | 53.3 / 59.2 | 31.3 / 31.9 | 95.04 | 242.56 | 57 | 5.44 / 0 | 72 | 1.00 |
| sustained-lru-cache | 8.43 | 52.57 | 53.2 / 59.2 | 31.3 / 31.9 | 95.43 | 245.26 | 59 | 0 / 0 | 19 | 1.00 |
| sustained-tokenizer | 8.44 | 52.59 | 53.2 / 59.2 | 31.3 / 31.9 | 96.00 | 246.22 | 61 | 0 / 0 | 19 | 1.00 |
| sustained-event-store | 8.42 | 52.49 | 53.2 / 59.2 | 31.3 / 31.9 | 95.60 | 245.36 | 62 | 0 / 0 | 20 | 1.00 |
| context-32k | 5.05 | 31.18 | 53.5 / 59.2 | 31.3 / 31.9 | 93.23 | 237.75 | 64 | 0 / 0 | 23 | 1.00 |
| context-64k | 3.89 | 23.95 | 53.4 / 59.2 | 31.3 / 31.9 | 94.63 | 239.70 | 64 | 0 / 0 | 30 | 1.00 |
| conversation-64k-replay | 8.42 | 52.44 | 53.7 / 59.2 | 31.3 / 31.9 | 95.89 | 246.51 | 65 | 0 / 0 | 12 | 1.00 |
| conversation-64k-followup | 8.12 | 50.61 | 53.7 / 59.2 | 31.3 / 31.9 | 95.61 | 245.32 | 65 | 0 / 0 | 7 | 1.00 |
| context-120k | 3.09 | 19.64 | 57.6 / 59.2 | 31.3 / 31.9 | 96.29 | 242.79 | 68 | 0 / 18 | 95 | 1.00 |
| reasoning-medium | 6.72 | 43.04 | 55.8 / 59.2 | 31.3 / 31.9 | 78.17 | 203.40 | 68 | 0 / 0 | 6 | 1.00 |

Decode is a client estimate: (output tokens - 1) / (last - first output). Prefill is reported by the engine and is empty when the server reports none.

<!-- END GENERATED RESULTS -->

---

[Recipe](../recipe.md) · [Configuration](configuration.md) · [Build and run](../setup.md) · [Profile YAML](profile.yaml) · [Results data](results.json)
