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

### Restore a backed-up model bundle

The data root is `~/llm-recipes` unless you set `LLM_RECIPES_HOME` or pass `--models`. Restore the files directly into these directories, without an extra snapshot directory:

| Bundle | Restore directory |
| --- | --- |
| EXL3 target | `<data-root>/models/qwen3.8-27b-exl3-3bpw/` |
| Original DFlash2 draft, if needed for conversion | `<data-root>/models/qwen3.8-27b-dflash2-source/` |

For the target, restore both `model-00001-of-00002.safetensors` and `model-00002-of-00002.safetensors`, `model.safetensors.index.json`, and all locked sidecars: `LICENSE`, `README.md`, `chat_template.jinja`, `config.json`, `generation_config.json`, `merges.txt`, `preprocessor_config.json`, `quantization_config.json`, `tokenizer.json`, `tokenizer_config.json`, `video_preprocessor_config.json`, and `vocab.json`. The original draft needs `README.md`, `config.json`, and `model.safetensors`.

Do not restore downloaded receipts, cache files, or other quantizations into either bundle. The [model lock](config/models.lock.json) identifies the exact revision, sizes, and digests. With the pinned runtime image installed, preview and approve verification of the restored target:

```bash
llm-recipes prepare tabbyapi-qwen3.8-27b-exl3 --draft off --dry-run
llm-recipes prepare tabbyapi-qwen3.8-27b-exl3 --draft off
```

A complete restore requires no network access; preview lists any missing files before approval. Leave out `--draft off` to prepare the converted draft as well. Prepare records verification under `<data-root>/recipes/tabbyapi-qwen3.8-27b-exl3/prepared/exl3-source/`. Start requires that evidence and does not rehash unchanged weights. Missing or conflicting files are reported; Prepare never overwrites conflicting source files.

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
