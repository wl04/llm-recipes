# Build and run ComfyUI

From the checkout, build the pinned image and run the model-free GPU check. The build command prints the image ID and the check prints the selected GPU and Torch/HIP versions.

```bash
python3 scripts/build_runtime.py comfyui --recipe comfyui --check
python3 scripts/install.py install
llm-recipes doctor comfyui
llm-recipes start comfyui --detach
```

Open <http://127.0.0.1:8188/>. Use `llm-recipes logs comfyui --follow` to watch startup and `llm-recipes stop comfyui` to stop the server. The browser can also be opened from the Instances tab of `llm-recipes tui`.

```bash
python3 scripts/check_comfyui.py --service-only
python3 scripts/check_comfyui.py --prepare
python3 scripts/check_comfyui.py
```

`--service-only` needs no checkpoint. `--prepare` explicitly downloads and verifies the 3.97 GiB checkpoint. The last command queues two jobs and reports the elapsed time and persistent PNG path for each. Use `--port` on both start and check for a nondefault host port, and `--models` on both for a nondefault data root (or set `LLM_RECIPES_HOME`).

## Upgrade ComfyUI

Run these commands from the main checkout. Stage the latest stable release, or add `--release vX.Y.Z` to select an exact tag. Staging needs no Docker or checkpoint. It uses `uv` only when the upstream Python requirements change. ComfyUI retains the selected AMD image, Python, Torch, and torchvision; ROCm and Torch version overrides are not supported.

```bash
python3 scripts/upgrade_runtime.py comfyui --prepare-only
python3 scripts/upgrade_runtime.py comfyui --resume <key> --image-only
```

Replace `<key>` with the printed candidate key. To build independently of the upgrader, run `python3 scripts/build_runtime.py comfyui --version <key> --check` from the printed candidate checkout. `--recipe comfyui` follows that checkout's recipe selection, and omitting `--recipe` and `--version` uses the top-level runtime pins. `--tag` overrides only the local image tag. `--check` never needs a model.

Stop running launcher instances, prepare the pinned checkpoint explicitly if needed, and run the full trial:

```bash
python3 scripts/check_comfyui.py --prepare
python3 scripts/upgrade_runtime.py comfyui --resume <key>
python3 scripts/install.py install
python3 scripts/upgrade_runtime.py comfyui --adopt <key>
```

The full trial verifies the checkpoint and runs cold and warm generation. It recreates the candidate server and checks that the uploaded input, saved workflow, and generated images remain readable. Trial data, logs, and the acceptance receipt are under `<data root>/comfyui-trials/`; the server cannot write to your live ComfyUI data. Only a completed, matching trial can be adopted. Adoption backs up the live `user/` directory under `<data root>/comfyui-backups/`. Do not start another ComfyUI instance while adopting.

Use `python3 scripts/upgrade_runtime.py comfyui --delete <key>` to discard an unpublished trial or roll back a local adoption. Stop any candidate instances first. Rollback restores the runtime selection, not the user-data backup; restore that backup separately if needed. Live checkpoints, inputs, outputs, and workflows are not removed.

[Storage, exact pins, and workstation acceptance](../../docs/runtimes/comfyui.md) · [Recipe](recipe.md)
