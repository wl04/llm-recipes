# Qwen3.8-27B EXL3 setup

Run the 3 bpw target with a 3 bpw DFlash2 draft, optional GPU vision, and TabbyAPI. Tested on RX 9070 XT (16 GB VRAM), Ryzen 7 9800X3D, and 64 GB RAM.

## Runtime and capacity

Build the image selected by this recipe and run the GPU check:

```bash
python3 scripts/build_runtime.py exllamav3-tabbyapi --recipe qwen3.8-27b-exl3 --check
```

See the shared [ExLlamaV3 / TabbyAPI runtime](../../docs/runtimes/exllamav3-tabbyapi.md#build-and-check).

## Prepare models

Allow approximately 16 GiB for downloads, plus space for converted weights, conversion working files, and the image/build cache. From the repository root:

```bash
recipe=recipes/qwen3.8-27b-exl3
bash runtimes/exllamav3-tabbyapi/scripts/prepare-models.sh "$recipe" download
bash runtimes/exllamav3-tabbyapi/scripts/prepare-models.sh "$recipe" quantize-draft
```

The optional third argument selects an external model directory, defaulting to the data root (`~/llm-recipes`, overridable with `LLM_RECIPES_HOME`). The launcher's `--models` uses the same default. The [model lock](config/models.lock.json) specifies source revisions and conversion options: a 3.0-bit draft target, `mul1` codebook, and output scales enabled.

Prepared folders under `~/llm-recipes/recipes/qwen3.8-27b-exl3/`:

| Folder | Contents |
|---|---|
| `qwen3.8-27b-exl3-3bpw` | Prepared target |
| `qwen3.8-27b-dflash2-source` | Original draft |
| `prepared/<build-key>/draft-conversion-work` | Conversion working files |
| `prepared/<build-key>/qwen3.8-27b-dflash2-exl3-3bpw` | Converted draft and metadata |

Use the final component of `runtime` in the selected [launch manifest](config/launch.json) for `<build-key>`. See [preparation and retry behavior](../../docs/runtimes/exllamav3-tabbyapi.md#preparation).

## Launch

```bash
llm-recipes start qwen3.8-27b-exl3 --detach
```

API `http://127.0.0.1:5000/v1` · [Model status](http://127.0.0.1:5000/ui/status) · [Chat](http://127.0.0.1:5000/ui/)

[Launch defaults](config/launch.json) · [Native settings](config/tabby.yml) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Baseline

```bash
llm-recipes-baseline run qwen3.8-27b-exl3
```

[Baseline prerequisites and results](../../docs/baseline.md#run-a-baseline)

## Pi

Thinking is enabled by default. Clients can set reasoning effort and budget. Select `tabby-local` / `qwen3.8-27b-exl3-3bpw` in Pi. [Pi setup](../../docs/clients/pi.md#configure-a-recipe) · [Provider settings](config/pi.models.json)

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py qwen3.8-27b-exl3
```

[Runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/exllamav3-tabbyapi.md)
