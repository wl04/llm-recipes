# 007 · 2026-12-07 — Baseline

<!-- BEGIN GENERATED RUN CONFIGURATION -->

## Run configuration

| Setting | Value |
|---|---|
| Runtime | Strata 0.1.70 (v0.2.23) |
| GPU stack | ROCm 10.2.0 · Radeon AI PRO R9700 · 32 GiB VRAM |
| Model | Qwen3.8-Flash-Next UD-IQ3_XXS · Strata |
| Context and cache | 131,072 tokens · INT8 KV · 32,768 configured GPU-resident cells |
| Drafting and vision | MTP · 4 draft tokens · CPU vision · 1,024 image tokens |
| Thinking | Off |

<!-- END GENERATED RUN CONFIGURATION -->

<!-- BEGIN GENERATED RESULTS -->

## Baseline results

Suite v3 · run complete · model `qwen3.8-flash-next-ud-iq3_xxs` · configured context 131,072 tokens

### Performance at a glance

| Case | Status | OK / tried | Input | Output | Cached input | First output (s) | First visible text (s) | Decode (tok/s) |
|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5/5 | 8,110 | 1,024 | 0 | 2.90 (2.84 to 2.96) | 2.90 (2.84 to 2.96) | 98.17 (96.75 to 102.61) |
| context-120k | ok | 2/2 | 119,492 | 1,024 | 0 | 34.18 (34.07 to 34.29) | 34.18 (34.07 to 34.29) | 89.92 (89.62 to 90.21) |
| context-64k | ok | 1/1 | 65,184 | 1,024 | 0 | 19.08 | 19.08 | 98.08 |
| conversation-64k-replay | ok | 1/1 | 65,184 | 1,024 | 65,177 | 0.065 | 0.065 | 95.86 |
| conversation-64k-followup | ok | 2/2 | 65,219 | 256 | 65,177 | 0.293 (0.285 to 0.302) | 0.293 (0.285 to 0.302) | 92.96 (89.67 to 96.24) |

### Functional checks

| Check | Status | Details |
|---|---|---|
| text | pass | 491 characters |
| tools | pass | forced call and fixed result handled |
| vision | pass | identity 2/2, detail 7/7 |

### Boot state

| Measurement | Value |
|---|---|
| Uptime | 6 min |
| RAM used / total (GiB) | 2.7 / 59.2 |
| Swap used / total (GiB) | 0.0 / 8.0 |
| GPU busy (%) | 1 |
| VRAM used / total (GiB) | 0.2 / 31.9 |
| GPU power (W) | 7.00 |
| GPU temperature (°C) | 27 |

Warmup: 3 requests, converged, 2.76 s.

### Cases

| Case | Status | Runs | Input tokens | Output tokens | Cached input | First output / visible (s) | Prefill (tok/s) | Decode (tok/s) | Draft acceptance | Finish |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5 | 8,110 | 1,024 | 0 | 2.90 / 2.90 | 2,817.58 | 98.17 | 61.4% | length |
| sustained-lru-cache | ok | 1 | 63 | 1,430 | 0 | 0.419 / 0.419 | 157.11 | 131.56 | 82.5% | stop |
| sustained-tokenizer | ok | 1 | 60 | 2,048 | 0 | 0.433 / 0.433 | 144.58 | 128.00 | 79.2% | length |
| sustained-event-store | ok | 1 | 55 | 2,048 | 0 | 0.393 / 0.393 | 147.06 | 129.74 | 83.4% | length |
| context-32k | ok | 1 | 32,536 | 978 | 0 | 10.10 / 10.10 | 3,231.30 | 92.05 | 60.5% | stop |
| context-64k | ok | 1 | 65,184 | 1,024 | 0 | 19.08 / 19.08 | 3,425.15 | 98.08 | 65.2% | length |
| conversation-64k-replay | ok | 1 | 65,184 | 1,024 | 65,177 | 0.065 / 0.065 | 184.21 | 95.86 | 62.2% | length |
| conversation-64k-followup | ok | 2 | 65,219 | 256 | 65,177 | 0.293 / 0.293 | 158.19 | 92.96 | 60.5% | length |
| context-120k | ok | 2 | 119,492 | 1,024 | 0 | 34.18 / 34.18 | 3,502.74 | 89.92 | 60.3% | length |
| reasoning-medium | ok | 1 | 117 | 661 | 0 | 0.323 / 6.99 | 386.14 | 95.39 | 60.2% | stop |

- Noise floor, context-8k (5 runs): first output 4.0%, decode rate 6.0% (range over median).
- Noise floor, context-120k (2 runs): first output 0.6%, decode rate 0.7% (range over median).

### Resources

| Case | Server CPU (cores) | System CPU busy (%) | RAM peak / total (GiB) | VRAM peak / total (GiB) | GPU busy (%) | GPU power (W) | GPU temp (°C) | Swap in / out (pages) | Samples | Max sample gap (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | 6.63 | 41.53 | 56.3 / 59.2 | 31.3 / 31.9 | 97.63 | 269.96 | 59 | 0 / 0 | 67 | 1.00 |
| sustained-lru-cache | 8.06 | 50.58 | 56.3 / 59.2 | 31.3 / 31.9 | 100 | 278.71 | 60 | 0 / 0 | 11 | 1.00 |
| sustained-tokenizer | 8.07 | 50.65 | 56.3 / 59.2 | 31.3 / 31.9 | 99.82 | 278.25 | 62 | 0 / 0 | 16 | 1.00 |
| sustained-event-store | 8.08 | 51.08 | 56.3 / 59.2 | 31.3 / 31.9 | 99.44 | 276.96 | 64 | 0 / 0 | 16 | 1.00 |
| context-32k | 4.69 | 29.13 | 56.3 / 59.2 | 31.3 / 31.9 | 97.78 | 274.07 | 65 | 0 / 0 | 20 | 1.00 |
| context-64k | 3.67 | 22.83 | 56.5 / 59.2 | 31.3 / 31.9 | 97.19 | 271.97 | 67 | 0 / 0 | 30 | 1.00 |
| conversation-64k-replay | 8.02 | 50.10 | 56.5 / 59.2 | 31.3 / 31.9 | 99.81 | 279.17 | 68 | 0 / 0 | 11 | 1.00 |
| conversation-64k-followup | 7.84 | 48.93 | 56.6 / 59.2 | 31.3 / 31.9 | 100 | 279.68 | 69 | 0 / 0 | 6 | 1.00 |
| context-120k | 2.92 | 18.19 | 55.7 / 59.2 | 31.3 / 31.9 | 98.50 | 276.80 | 72 | 0 / 0 | 91 | 1.00 |
| reasoning-medium | 7.96 | 50.06 | 55.4 / 59.2 | 31.3 / 31.9 | 100 | 275.51 | 72 | 0 / 0 | 7 | 1.00 |

Decode is a client estimate: (output tokens - 1) / (last - first output). Prefill is reported by the engine and is empty when the server reports none.

<!-- END GENERATED RESULTS -->

---

[Recipe](../recipe.md) · [Configuration](configuration.md) · [Build and run](../setup.md) · [Profile YAML](profile.yaml) · [Results data](results.json)
