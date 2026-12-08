# Set up Qwen3.8-Flash-Next / GGUF Unsloth UD-IQ4_XS

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py strata --recipe qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs --check
```

## Prepare models

The four target shards total 87.24 GiB. Allow additional space for the prepared files. The preparation command verifies the weights and prepares the model pack, tokenizer, Q8_0 CPU projector and Q2_0 MTP draft.

```bash
python3 runtimes/strata/scripts/prepare_models.py --recipe recipes/qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs
```

Strata lists 55 GiB of expert weights for this quantization. [Upstream model guide](https://github.com/Niko1221/Strata/blob/e654c31512de7dce66cd767c210ffb28d8e26fb9/docs/MODELS.md#unsloths-files-ud-iq4_xs-to-q8_0)

[Model lock](config/models.lock.json) · [Preparation and file layout](../../docs/runtimes/strata.md#preparation)

## Launch

```bash
llm-recipes start qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs --detach
```

API `http://127.0.0.1:8080/v1` · [Readiness](http://127.0.0.1:8080/health)

[Launch defaults](config/launch.json) · [Native settings](config/strata.json) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Select `strata-unsloth-iq4` / `qwen3.8-flash-next-ud-iq4_xs` in Pi. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/strata.md)
