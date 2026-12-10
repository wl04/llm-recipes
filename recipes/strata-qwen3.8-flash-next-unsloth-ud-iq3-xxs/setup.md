# Set up Qwen3.8-Flash-Next / GGUF Unsloth UD-IQ3_XXS

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py strata --recipe strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs --check
```

## Prepare models

The four target GGUF shards occupy **77.88 GiB on disk**. Budget about **110 GiB total** for a fresh model preparation, including the shards, model pack, tokenizer, Q8_0 CPU projector and files used to build the Q2_0 MTP draft.

```bash
llm-recipes prepare strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs --dry-run
llm-recipes prepare strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs
```

[Model lock](config/models.lock.json) · [Preparation and file layout](../../docs/runtimes/strata.md#preparation)

## Launch

```bash
llm-recipes start strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs --detach
```

API `http://127.0.0.1:8080/v1` · [Readiness](http://127.0.0.1:8080/health)

[Launch defaults](config/launch.json) · [Native settings](config/strata.json) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Select `strata-unsloth` / `qwen3.8-flash-next-ud-iq3_xxs` in Pi. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/strata.md)
