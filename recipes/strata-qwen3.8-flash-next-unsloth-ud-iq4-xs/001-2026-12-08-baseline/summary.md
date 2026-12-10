# 001 · 2026-12-08 — Baseline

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
| context-8k | ok | 5/5 | 8,110 | 1,024 | 0 | 3.06 (3.00 to 3.12) | 3.06 (3.00 to 3.12) | 86.11 (81.23 to 91.50) |
| context-120k | ok | 2/2 | 119,492 | 1,024 | 0 | 35.73 (35.57 to 35.89) | 35.73 (35.57 to 35.89) | 80.37 (77.96 to 82.78) |
| context-64k | ok | 1/1 | 65,184 | 1,024 | 0 | 19.23 | 19.23 | 83.22 |
| conversation-64k-replay | ok | 1/1 | 65,184 | 1,024 | 65,177 | 0.078 | 0.078 | 84.10 |
| conversation-64k-followup | ok | 2/2 | 65,219 | 256 | 65,177 | 0.328 (0.290 to 0.365) | 0.328 (0.290 to 0.365) | 77.58 (75.13 to 80.03) |

### Functional checks

| Check | Status | Details |
|---|---|---|
| text | pass | 500 characters |
| tools | pass | forced call and fixed result handled |
| vision | pass | identity 2/2, detail 7/7 |

### Boot state

| Measurement | Value |
|---|---|
| Uptime | 49 min |
| RAM used / total (GiB) | 7.0 / 59.2 |
| Swap used / total (GiB) | 0.0 / 8.0 |
| GPU busy (%) | 8 |
| VRAM used / total (GiB) | 0.3 / 31.9 |
| GPU power (W) | 23.00 |
| GPU temperature (°C) | 32 |

- GPU is 8% busy at start

Warmup: 3 requests, converged, 3.77 s.

### Cases

| Case | Status | Runs | Input tokens | Output tokens | Cached input | First output / visible (s) | Prefill (tok/s) | Decode (tok/s) | Draft acceptance | Finish |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5 | 8,110 | 1,024 | 0 | 3.06 / 3.06 | 2,669.47 | 86.11 | 64.2% | length |
| sustained-lru-cache | ok | 1 | 63 | 2,048 | 0 | 0.573 / 0.573 | 114.34 | 102.98 | 80.5% | length |
| sustained-tokenizer | ok | 1 | 60 | 2,048 | 0 | 0.553 / 0.553 | 113.21 | 104.43 | 78.0% | length |
| sustained-event-store | insufficient_sample | 1 | 55 | 96 | 0 | 0.584 / 0.584 | 98.74 | 83.76 | 89.6% | stop |
| context-32k | ok | 1 | 32,536 | 1,024 | 0 | 10.29 / 10.29 | 3,173.62 | 80.25 | 66.8% | length |
| context-64k | ok | 1 | 65,184 | 1,024 | 0 | 19.23 / 19.23 | 3,398.54 | 83.22 | 65.5% | length |
| conversation-64k-replay | ok | 1 | 65,184 | 1,024 | 65,177 | 0.078 / 0.078 | 142.86 | 84.10 | 66.9% | length |
| conversation-64k-followup | ok | 2 | 65,219 | 256 | 65,177 | 0.328 / 0.328 | 141.65 | 77.58 | 60.2% | length |
| context-120k | ok | 2 | 119,492 | 1,024 | 0 | 35.73 / 35.73 | 3,350.32 | 80.37 | 61.2% | length |
| reasoning-medium | ok | 1 | 117 | 866 | 0 | 0.379 / 11.46 | 328.65 | 75.20 | 63.3% | stop |

- Noise floor, context-8k (5 runs): first output 3.9%, decode rate 11.9% (range over median).
- Noise floor, context-120k (2 runs): first output 0.9%, decode rate 6.0% (range over median).
- sustained-event-store: Median output 96 tokens is below the 512-token minimum

### Resources

| Case | Server CPU (cores) | System CPU busy (%) | RAM peak / total (GiB) | VRAM peak / total (GiB) | GPU busy (%) | GPU power (W) | GPU temp (°C) | Swap in / out (pages) | Samples | Max sample gap (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | 7.04 | 46.37 | 56.0 / 59.2 | 31.4 / 31.9 | 96.07 | 245.20 | 59 | 0 / 0 | 75 | 1.00 |
| sustained-lru-cache | 8.45 | 57.19 | 56.1 / 59.2 | 31.4 / 31.9 | 94.92 | 241.58 | 61 | 0 / 0 | 20 | 1.00 |
| sustained-tokenizer | 8.45 | 57.73 | 56.5 / 59.2 | 31.4 / 31.9 | 95.61 | 244.32 | 62 | 0 / 0 | 20 | 1.00 |
| sustained-event-store | 7.49 | 53.70 | 56.5 / 59.2 | 31.4 / 31.9 | 99.33 | 217.24 | 62 | 0 / 0 | 2 | 1.00 |
| context-32k | 5.23 | 38.52 | 56.7 / 59.2 | 31.4 / 31.9 | 93.78 | 238.22 | 63 | 0 / 0 | 23 | 1.00 |
| context-64k | 4.09 | 28.12 | 56.3 / 59.2 | 31.4 / 31.9 | 91.91 | 232.78 | 65 | 0 / 0 | 32 | 1.00 |
| conversation-64k-replay | 8.43 | 55.93 | 56.4 / 59.2 | 31.4 / 31.9 | 96.67 | 248.84 | 65 | 0 / 0 | 12 | 1.00 |
| conversation-64k-followup | 8.25 | 54.38 | 56.3 / 59.2 | 31.4 / 31.9 | 96.06 | 244.95 | 66 | 0 / 0 | 7 | 1.00 |
| context-120k | 3.12 | 21.52 | 56.3 / 59.2 | 31.4 / 31.9 | 98.07 | 246.99 | 69 | 0 / 0 | 97 | 1.00 |
| reasoning-medium | 8.33 | 55.24 | 56.2 / 59.2 | 31.4 / 31.9 | 93.76 | 234.14 | 69 | 0 / 0 | 12 | 1.00 |

Decode is a client estimate: (output tokens - 1) / (last - first output). Prefill is reported by the engine and is empty when the server reports none.

<!-- END GENERATED RESULTS -->

---

[Recipe](../recipe.md) · [Configuration](configuration.md) · [Build and run](../setup.md) · [Profile YAML](profile.yaml) · [Results data](results.json)
