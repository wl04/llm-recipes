# Qwen3.8-Flash-Next / Unsloth Dynamic v3.1 UD-IQ3_XXS

## Runtime and capacity

Allow 110 GiB of free disk space for model preparation. See the [experiment table](recipe.md#experiments) for measured GPUs and capacities. From the repository root, build the pinned image and check GPU access:

```bash
recipe=qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs
python3 scripts/build_runtime.py strata --recipe "$recipe" --check
```

## Prepare models

```bash
python3 runtimes/strata/scripts/prepare_models.py --recipe "recipes/$recipe"
```

The [model lock](config/models.lock.json) selects four target shards, the shared Q8_0 CPU projector and Q2_0 MTP. See [prepared files and shared weights](../../docs/runtimes/strata.md#preparation).

## Test a runtime upgrade

With this recipe already prepared and the GPU free, run `python3 scripts/upgrade_runtime.py "$recipe"` from the repository root. The upgrader checks that the candidate loads and generates, then prints separate adopt, discard, and optional baseline commands. See [runtime upgrades](../../docs/launcher.md#upgrade-a-container-runtime).

## Launch

With the [launcher installed](../../README.md#quick-start) and the GPU free:

```bash
llm-recipes doctor "$recipe"
llm-recipes start "$recipe" --detach
curl --retry 90 --retry-delay 2 --retry-all-errors -fsS http://127.0.0.1:8080/health
```

The [launch defaults](config/launch.json) are 131,072 context tokens, MTP on and CPU vision. The OpenAI-compatible API is at `http://127.0.0.1:8080/v1`. See [native settings](config/strata.json) and [launch overrides](../../docs/launcher.md#launch-options).

Unsloth uses BF16 conversion for small tensors and keeps experts in their published formats. With `STRATA_ROUTE_TAIL_SKIP=0`, Strata includes all routed experts during draft verification, even on a GPU cache miss.

## Baseline

Run with the installed command:

```bash
llm-recipes-baseline run "$recipe"
```

## Pi

With [Pi installed](../../docs/clients/pi.md#configure-a-recipe), launch the recipe and select `strata-unsloth` / `Qwen3.8-Flash-Next-UD-IQ3_XXS` in Pi’s model picker. [Provider settings](config/pi.models.json)

## Logs and stopping

```bash
llm-recipes logs "$recipe" --follow
# Press Ctrl+C to leave the log viewer.
llm-recipes stop "$recipe"
```

See [launcher controls](../../docs/launcher.md#foreground-and-background-execution) and [Strata file logs](../../docs/runtimes/strata.md#serving).

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/strata.md)
