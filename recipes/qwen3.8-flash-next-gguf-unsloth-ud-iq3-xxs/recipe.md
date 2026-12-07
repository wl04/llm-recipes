# Qwen3.8-Flash-Next / GGUF Unsloth UD-IQ3_XXS

Prepared configuration for Unsloth Dynamic v3.1 UD-IQ3_XXS with Strata HIP, Q2_0 MTP drafting, INT8 K/V, and CPU vision. The default context is 131,072 tokens. Strata sizes the GPU expert cache automatically. The recipe requests resident expert mode to keep the remaining experts in host RAM when they fit. The full KV cache starts in VRAM when it fits.

[**Build and run this recipe**](setup.md)

<!-- BEGIN GENERATED EXPERIMENTS -->

## Experiments

| Experiment | GPU and memory | Runtime | Configuration | Results |
|---|---|---|---|---|
| 008 · 2026-12-07 — Baseline | Radeon AI PRO R9700 (gfx1201) · 32 GiB VRAM | Strata 0.1.75.0 (v0.2.28) / ROCm 10.2.0 | [Configuration](008-2026-12-07-baseline/configuration.md) | [Results](008-2026-12-07-baseline/summary.md) |
| 007 · 2026-12-07 — Baseline | Radeon AI PRO R9700 · 32 GiB VRAM | Strata 0.1.70 (v0.2.23) / ROCm 10.2.0 | [Configuration](007-2026-12-07-baseline/configuration.md) | [Results](007-2026-12-07-baseline/summary.md) |
| 006 · 2026-11-29 — Baseline | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.70 (v0.2.23) / ROCm 10.2.0 | [Configuration](006-2026-11-29-baseline/configuration.md) | [Results](006-2026-11-29-baseline/summary.md) |
| 005 · 2026-11-21 — Baseline | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.64 (v0.2.18) / ROCm 10.2.0 | [Configuration](005-2026-11-21-baseline/configuration.md) | [Results](005-2026-11-21-baseline/summary.md) |
| 004 · 2026-11-21 — Baseline tail skip off | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.64 (v0.2.18) / ROCm 10.2.0 | [Configuration](004-2026-11-21-baseline-tail-skip-off/configuration.md) | [Results](004-2026-11-21-baseline-tail-skip-off/summary.md) |
| 003 · 2026-11-15 — Coding | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.59.1 (v0.2.13 + 95 commits) / ROCm 10.1.0 | [Configuration](003-2026-11-15-coding/configuration.md) | [Results](003-2026-11-15-coding/summary.md) |
| 002 · 2026-11-15 — Baseline | Radeon RX 9070/9070 XT/9070 GRE (gfx1201) · 16 GiB VRAM | Strata 0.1.59.1 (v0.2.13 + 95 commits) / ROCm 10.1.0 | [Configuration](002-2026-11-15-baseline/configuration.md) | [Results](002-2026-11-15-baseline/summary.md) |
| 001 · 2026-11-14 — Baseline | AMD Radeon RX 9070 XT (gfx1201) · 16 GiB VRAM | Strata 0.1.59.1 (v0.2.13 + 95 commits) / ROCm 10.1.0 | [Configuration](001-2026-11-14-baseline/configuration.md) | [Results](001-2026-11-14-baseline/summary.md) |

<!-- END GENERATED EXPERIMENTS -->

---

[All recipes](../../README.md) · [Runtime](../../docs/runtimes/strata.md)
