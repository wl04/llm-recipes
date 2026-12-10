# Set up ComfyUI

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py comfyui --recipe comfyui --check
```

## Prepare models

The browser service can start without a model. For the generation check, download and verify the 3.97 GiB Stable Diffusion v1.5 checkpoint.

```bash
python3 scripts/check_comfyui.py --prepare
```

[Model lock](config/models.lock.json) · [Model storage](../../docs/runtimes/comfyui.md#persistent-storage)

### Restore locked assets

The data root defaults to `~/llm-recipes`. Use the same `--models` value or `LLM_RECIPES_HOME` for preparation, launch, and checks. For each asset, place the file from your backup or browser download at `<data-root>/models/<model_id>/<filename>`, exactly as specified in [the smoke lock](config/models.lock.json) or the [workflow locks](config/workflows/). Keep any subfolder in the locked filename.

For example, restore the smoke checkpoint to `<data-root>/models/sd-v1-5/v1-5-pruned-emaonly.safetensors`, without inserting a `checkpoints/` folder. ComfyUI sees that file in its `checkpoints` category.

Run the smoke preparation above or the optional preparation command in the use-case guide to verify the restored bytes. Preparation checks size and SHA-256, fetches only missing locked files, and can resume interrupted downloads. Start mounts available verified files read-only; absent or invalid optional files are omitted. If you prepare or restore files after opening ComfyUI, stop and start the instance to make them available.

## Launch

```bash
llm-recipes start comfyui --detach
```

[Browser UI](http://127.0.0.1:8188/) · [Launch defaults](config/launch.json) · [Launcher commands](../../docs/launcher.md#recipes-and-instances)

## Check generation

```bash
python3 scripts/check_comfyui.py --service-only
python3 scripts/check_comfyui.py
```

The first command checks readiness. The second runs two image jobs and reports their times and PNG paths. For a custom port or data root, use the same `--port` or `--models` value for launch and checks.

## Test a runtime upgrade

```bash
python3 scripts/upgrade_runtime.py comfyui --prepare-only
```

Use the printed candidate key for the build and generation checks. [Runtime upgrade procedure](../../docs/runtimes/comfyui.md#runtime-upgrade)

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/comfyui.md)
