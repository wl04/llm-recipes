# Set up Qwen3.8-27B / EXL3 turboderp 3 bpw

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py exllamav3-tabbyapi --recipe tabbyapi-qwen3.8-27b-exl3 --check
```

## Prepare models

Allow approximately 16 GiB for the target and draft downloads, plus space for the image, build cache and draft conversion. Download both models and convert the DFlash2 draft to 3 bpw using the locked `mul1` codebook and output scales.

```bash
recipe=recipes/tabbyapi-qwen3.8-27b-exl3
bash runtimes/exllamav3-tabbyapi/scripts/prepare-models.sh "$recipe" download
bash runtimes/exllamav3-tabbyapi/scripts/prepare-models.sh "$recipe" quantize-draft
```

[Model lock](config/models.lock.json) · [Preparation and file layout](../../docs/runtimes/exllamav3-tabbyapi.md#preparation)

## Launch

```bash
llm-recipes start tabbyapi-qwen3.8-27b-exl3 --detach
```

API `http://127.0.0.1:5000/v1` · [Model status](http://127.0.0.1:5000/ui/status) · [Chat](http://127.0.0.1:5000/ui/)

[Launch defaults](config/launch.json) · [Native settings](config/tabby.yml) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run tabbyapi-qwen3.8-27b-exl3
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Select `tabby-local` / `qwen3.8-27b-exl3-3bpw` in Pi. Thinking is enabled by default. Clients can set reasoning effort and budget. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py tabbyapi-qwen3.8-27b-exl3
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/exllamav3-tabbyapi.md)
