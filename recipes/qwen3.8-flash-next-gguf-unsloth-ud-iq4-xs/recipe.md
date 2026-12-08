# Qwen3.8-Flash-Next / GGUF Unsloth UD-IQ4_XS

Serve Unsloth’s four-shard UD-IQ4_XS with Strata on ROCm. The recipe requests a 131,072-token context, automatic GPU expert and KV cache sizing, MTP drafting and CPU vision.

Strata lists 55 GiB of expert weights. On the R9700 workstation, check the engine log for expert placement and the baseline for peak RAM and swap usage. This hardware and quantization combination is awaiting its first measurement. [Upstream model guide](https://github.com/Niko1221/Strata/blob/e654c31512de7dce66cd767c210ffb28d8e26fb9/docs/MODELS.md#unsloths-files-ud-iq4_xs-to-q8_0)

[**Build and run this recipe**](setup.md)

<!-- BEGIN GENERATED EXPERIMENTS -->
<!-- END GENERATED EXPERIMENTS -->

---

[All recipes](../../README.md) · [Runtime](../../docs/runtimes/strata.md)
