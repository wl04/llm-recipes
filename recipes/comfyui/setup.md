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

### Add models from the browser

1. Open the workflow in **Templates**. If it needs weights, open **View details → Missing Models** and click **Download** beside each missing file. In the self-hosted UI this starts a browser download.
2. In your desktop file manager, open `~/llm-recipes/recipes/comfyui/models/`. If you set `LLM_RECIPES_HOME` or launched with `--models`, replace `~/llm-recipes` with that data root. Move each completed download into the subfolder shown by ComfyUI, creating it if needed. Keep the original filename. The running container reads these folders from the host.
3. Click **Refresh** in the missing-models list, or press **R** on the canvas to refresh node definitions. Select the file in its loader if needed. [ComfyUI template and download instructions](https://docs.comfy.org/interface/features/template)

Each use-case guide also includes an optional preparation command. It checks file sizes and SHA-256 hashes, reuses matching files (including browser downloads), and resumes interrupted transfers when the server supports byte ranges. Supply the same `--models` data root used at launch, or set `LLM_RECIPES_HOME`.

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
