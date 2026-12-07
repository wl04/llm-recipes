# 006 · 2026-11-29 — Baseline

<!-- BEGIN GENERATED RUN CONFIGURATION -->

## Run configuration

| Setting | Value |
|---|---|
| Runtime | Strata 0.1.70 (v0.2.23) |
| GPU stack | ROCm 10.2.0 · Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM |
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
| context-8k | ok | 5/5 | 8,110 | 1,024 | 0 | 3.21 (3.15 to 3.26) | 3.21 (3.15 to 3.26) | 83.38 (79.68 to 89.27) |
| context-120k | ok | 2/2 | 119,492 | 1,024 | 0 | 37.65 (37.57 to 37.73) | 37.65 (37.57 to 37.73) | 81.61 (79.88 to 83.33) |
| context-64k | ok | 1/1 | 65,184 | 981 | 0 | 20.31 | 20.31 | 80.66 |
| conversation-64k-replay | ok | 1/1 | 65,184 | 939 | 65,177 | 0.089 | 0.089 | 83.02 |
| conversation-64k-followup | ok | 2/2 | 65,219 | 256 | 65,177 | 0.535 (0.414 to 0.656) | 0.535 (0.414 to 0.656) | 83.74 (81.07 to 86.40) |

### Functional checks

| Check | Status | Details |
|---|---|---|
| text | pass | 491 characters |
| tools | pass | forced call and fixed result handled |
| vision | pass | identity 2/2, detail 7/7 |

### Boot state

| Measurement | Value |
|---|---|
| Uptime | 2 min |
| RAM used / total (GiB) | 2.2 / 59.2 |
| Swap used / total (GiB) | 0.0 / 8.0 |
| GPU busy (%) | 1 |
| VRAM used / total (GiB) | 0.2 / 15.9 |
| GPU power (W) | 10.00 |
| GPU temperature (°C) | 30 |

Warmup: 2 requests, converged, 2.67 s.

### Cases

| Case | Status | Runs | Input tokens | Output tokens | Cached input | First output / visible (s) | Prefill (tok/s) | Decode (tok/s) | Draft acceptance | Finish |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | ok | 5 | 8,110 | 1,024 | 0 | 3.21 / 3.21 | 2,549.86 | 83.38 | 64.2% | length |
| sustained-lru-cache | ok | 1 | 63 | 2,048 | 0 | 0.646 / 0.646 | 101.29 | 96.98 | 74.9% | length |
| sustained-tokenizer | ok | 1 | 60 | 2,048 | 0 | 0.606 / 0.606 | 103.09 | 110.57 | 84.4% | length |
| sustained-event-store | ok | 1 | 55 | 2,048 | 0 | 0.583 / 0.583 | 98.39 | 109.79 | 84.4% | length |
| context-32k | ok | 1 | 32,536 | 1,024 | 0 | 10.41 / 10.41 | 3,138.12 | 77.26 | 65.2% | length |
| context-64k | ok | 1 | 65,184 | 981 | 0 | 20.31 / 20.31 | 3,218.80 | 80.66 | 65.0% | stop |
| conversation-64k-replay | ok | 1 | 65,184 | 939 | 65,177 | 0.089 / 0.089 | 125 | 83.02 | 63.8% | stop |
| conversation-64k-followup | ok | 2 | 65,219 | 256 | 65,177 | 0.535 / 0.535 | 83.75 | 83.74 | 70.2% | length |
| context-120k | ok | 2 | 119,492 | 1,024 | 0 | 37.65 / 37.65 | 3,179.77 | 81.61 | 65.2% | length |
| reasoning-medium | ok | 1 | 117 | 426 | 0 | 0.434 / 5.44 | 286.06 | 78.53 | 64.4% | stop |

- Noise floor, context-8k (5 runs): first output 3.4%, decode rate 11.5% (range over median).
- Noise floor, context-120k (2 runs): first output 0.4%, decode rate 4.2% (range over median).

### Resources

| Case | Server CPU (cores) | System CPU busy (%) | RAM peak / total (GiB) | VRAM peak / total (GiB) | GPU busy (%) | GPU power (W) | GPU temp (°C) | Swap in / out (pages) | Samples | Max sample gap (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| context-8k | 6.71 | 41.96 | 56.6 / 59.2 | 15.3 / 15.9 | 97.00 | 249.82 | 52 | 0 / 0 | 77 | 1.00 |
| sustained-lru-cache | 8.06 | 50.96 | 56.7 / 59.2 | 15.3 / 15.9 | 100 | 261.06 | 53 | 0 / 0 | 22 | 1.00 |
| sustained-tokenizer | 8.06 | 50.40 | 56.6 / 59.2 | 15.3 / 15.9 | 99.84 | 262.42 | 53 | 0 / 0 | 19 | 1.00 |
| sustained-event-store | 7.99 | 49.95 | 56.6 / 59.2 | 15.3 / 15.9 | 99.84 | 262.47 | 53 | 0 / 0 | 19 | 1.00 |
| context-32k | 5.10 | 31.61 | 56.6 / 59.2 | 15.3 / 15.9 | 97.34 | 258.43 | 54 | 0 / 0 | 24 | 1.00 |
| context-64k | 3.86 | 23.87 | 56.1 / 59.2 | 15.3 / 15.9 | 97.63 | 268.21 | 54 | 0 / 0 | 32 | 1.00 |
| conversation-64k-replay | 8.07 | 50.40 | 56.1 / 59.2 | 15.3 / 15.9 | 99.48 | 264.91 | 54 | 0 / 0 | 12 | 1.00 |
| conversation-64k-followup | 7.53 | 47.11 | 56.2 / 59.2 | 15.3 / 15.9 | 97.91 | 247.80 | 54 | 0 / 0 | 7 | 1.00 |
| context-120k | 2.98 | 18.33 | 56.6 / 59.2 | 15.3 / 15.9 | 98.35 | 275.14 | 56 | 0 / 0 | 101 | 1.00 |
| reasoning-medium | 8.07 | 50.24 | 56.3 / 59.2 | 15.3 / 15.9 | 99.83 | 245.68 | 55 | 0 / 0 | 6 | 1.00 |

Decode is a client estimate: (output tokens - 1) / (last - first output). Prefill is reported by the engine and is empty when the server reports none.

<!-- END GENERATED RESULTS -->

---

[Recipe](../recipe.md) · [Configuration](configuration.md) · [Build and run](../setup.md) · [Profile YAML](profile.yaml) · [Results data](results.json)
