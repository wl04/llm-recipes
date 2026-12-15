# Set up Qwen3.8-Flash-Next / GGUF Unsloth UD-IQ4_XS

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py strata --recipe strata-qwen3.8-flash-next-unsloth-ud-iq4-xs --check
```

## Prepare models

The four target GGUF shards occupy **87.24 GiB on disk**. Budget about **120 GiB total** for a fresh model preparation, including the shards, model pack, tokenizer, Q8_0 CPU projector and files used to build the Q2_0 MTP draft.

To restore the IQ4_XS bundle, place all four GGUF shards in `<data-root>/models/qwen3.8-flash-next-unsloth-ud-iq4-xs/UD-IQ4_XS/` with the exact filenames in the [model lock](config/models.lock.json). For CPU vision, restore `mmproj-Qwen3.8-Flash-Next-BF16.gguf` to `<data-root>/models/qwen3.8-flash-next-ista-mmproj-bf16/`. Keep a separate backup. Preparation verifies restored bytes against the lock before using them and refuses to overwrite conflicts.

```bash
llm-recipes prepare strata-qwen3.8-flash-next-unsloth-ud-iq4-xs --dry-run
llm-recipes prepare strata-qwen3.8-flash-next-unsloth-ud-iq4-xs
```

[Model lock](config/models.lock.json) · [Preparation and file layout](../../docs/runtimes/strata.md#preparation)

## Launch

```bash
llm-recipes start strata-qwen3.8-flash-next-unsloth-ud-iq4-xs --detach
```

API `http://127.0.0.1:8080/v1` · [Readiness](http://127.0.0.1:8080/health)

[Launch defaults](config/launch.json) · [Native settings](config/strata.json) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run strata-qwen3.8-flash-next-unsloth-ud-iq4-xs
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Select `strata-unsloth-iq4` / `qwen3.8-flash-next-ud-iq4_xs` in Pi. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py strata-qwen3.8-flash-next-unsloth-ud-iq4-xs
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/strata.md)
