# Qwen3.8-Flash-Next / GGUF ISTA IQ3_XXS

Serve ISTA-DASLab’s GSQ-RCO IQ3_XXS quantization of Qwen3.8-Flash-Next with Strata on ROCm. The default launch uses a 131,072-token context, INT8 KV cache, Q2_0 MTP drafting and CPU vision.

[**Build and run this recipe**](setup.md)

<!-- BEGIN GENERATED EXPERIMENTS -->

## Experiments

| Experiment | GPU and memory | Runtime | Configuration | Results |
|---|---|---|---|---|
| 003 · 2026-11-24 — Baseline | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.67 (v0.2.21) / ROCm 10.2.0 | [Configuration](003-2026-11-24-baseline/configuration.md) | [Results](003-2026-11-24-baseline/summary.md) |
| 002 · 2026-11-12 — Long coding session in Pi | AMD Radeon RX 9070 XT (gfx1201) · 16 GiB VRAM | Strata 0.1.59.1 (v0.2.13 + 95 commits) / ROCm 10.1.0 | [Configuration](002-2026-11-12-coding-medium/configuration.md) | [Results](002-2026-11-12-coding-medium/summary.md) |
| 001 · 2026-11-14 — Baseline | AMD Radeon RX 9070 XT (gfx1201) · 16 GiB VRAM | Strata 0.1.59.1 (v0.2.13 + 95 commits) / ROCm 10.1.0 | [Configuration](001-2026-11-14-baseline/configuration.md) | [Results](001-2026-11-14-baseline/summary.md) |

<!-- END GENERATED EXPERIMENTS -->

---

[All recipes](../../README.md) · [Runtime](../../docs/runtimes/strata.md)
