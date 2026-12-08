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
