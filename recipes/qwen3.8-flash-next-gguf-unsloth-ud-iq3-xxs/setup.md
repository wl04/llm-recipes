# Qwen3.8-Flash-Next / Unsloth Dynamic v3.1 UD-IQ3_XXS

## Runtime and capacity

Allow 110 GiB of free disk space for model preparation. See the [experiment table](recipe.md#experiments) for measured GPUs and capacities. From the repository root, build the pinned image and check GPU access:

```bash
python3 scripts/build_runtime.py strata --recipe qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs --check
```

## Prepare models

```bash
python3 runtimes/strata/scripts/prepare_models.py --recipe recipes/qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs
```

The [model lock](config/models.lock.json) selects four target shards, the shared Q8_0 CPU projector and Q2_0 MTP. See [prepared files and shared weights](../../docs/runtimes/strata.md#preparation).

## Launch

```bash
llm-recipes start qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs --detach
```

API `http://127.0.0.1:8080/v1` · [Readiness](http://127.0.0.1:8080/health)

[Launch defaults](config/launch.json) · [Native settings](config/strata.json) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Select `strata-unsloth` / `qwen3.8-flash-next-ud-iq3_xxs` in Pi. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/strata.md)
