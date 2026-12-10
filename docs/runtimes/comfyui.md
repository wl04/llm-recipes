# ComfyUI on ROCm

[Build and run the recipe](../../recipes/comfyui/setup.md). The image probe requires exactly one visible GPU matching the build lock's `gpu_arch` (`gfx1201`), even on hosts with an integrated Radeon. It selects the discrete GPU before starting ComfyUI and uses upstream attention and dynamic VRAM defaults. Keep the unauthenticated browser service on loopback. The server runs with custom and partner nodes disabled and the frontend in offline mode.

## Build pins

| Component | Pin |
| --- | --- |
| AMD Ubuntu 24.04 image | `rocm/pytorch:rocm10.2.0_ubuntu24.04_py3.12_pytorch_release_2.15.0` at `sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1` |
| AMD framework | Python 3.12, `torch==2.15.0+rocm10.2.0`, `torchvision==0.29.2+rocm10.2.0` |
| ComfyUI | `v0.46.0` at `a277b5bf213e8a44fa34817b7770b54f86ef4cea` |
| Smoke checkpoint | `stable-diffusion-v1-5/stable-diffusion-v1-5` at `451f4fe16113bff5a5d2269ed5ad43b0592e9a14` |

The [image lock](../../runtimes/comfyui/container/versions.lock.json) pins the source and dependency lock checksums. Hashed wheels install in a separate directory without reinstalling Torch, torchvision, or the AMD GPU packages. The build does not download models. The CPU framework wheel references in `requirements.in` are only used to resolve Python dependencies when generating the lock; neither wheel is included in the lock or installed in the image. The [model lock](../../recipes/comfyui/config/models.lock.json) pins the external checkpoint filename, size, and SHA-256.

## Persistent storage

Source files are stored at `<data-root>/models/<model_id>/<filename>` using the values in the recipe locks. Preparation records verified file identities in the private runtime prefix. Start mounts only verified files, read-only, in their ComfyUI categories. It reuses those records for unchanged files and hashes files without matching evidence. Missing files are omitted; invalid files are omitted with a warning. Neither blocks the browser service. Smoke tests require their own verified checkpoint. Recipe removal does not delete the source files. See [restore instructions](../../recipes/comfyui/setup.md#restore-locked-assets).

Writable storage under `~/llm-recipes/recipes/comfyui/` by default:

| Folder | Access | Contents |
| --- | --- | --- |
| `input/` | Writable | Browser uploads. |
| `output/` | Writable | Saved images, including `output/smoke/` from the acceptance graph. |
| `user/` | Writable | ComfyUI user data, including saved workflows. |

The launcher creates writable directories on start; deletion of these recipe-owned user directories requires separate authorization. Different instances of this recipe share those directories; use a separate data root if you need isolation. `~/llm-recipes/logs/comfyui/server.log` retains the selected GPU record and upstream logs across restarts. The adjacent `facts.json` records the current image ID and launch configuration. Neither requires a running container to read. `doctor` warns if the optional smoke checkpoint is absent and checks its size when present; it never downloads or rehashes it.

## Runtime upgrade

Run these commands from the main checkout. Stage the latest stable release, or add `--release vX.Y.Z` to select an exact tag. Staging needs no Docker or checkpoint. It uses `uv` only when the upstream Python requirements change. ComfyUI retains the selected AMD image, Python, Torch, and torchvision; ROCm and Torch version overrides are not supported.

```bash
python3 scripts/upgrade_runtime.py comfyui --prepare-only
python3 scripts/upgrade_runtime.py comfyui --resume <key> --image-only
```

Replace `<key>` with the printed candidate key. To build independently of the upgrader, run `python3 scripts/build_runtime.py comfyui --version <key> --check` from the printed candidate checkout. `--recipe comfyui` follows that checkout's recipe selection, and omitting `--recipe` and `--version` uses the top-level runtime pins. `--tag` overrides only the local image tag. `--check` never needs a model.

Asset preparation can target a concrete recipe directory with `scripts/prepare_comfyui_models.py --recipe <directory> --models <data-root>`. Add a workflow name to prepare that workflow's locked files, or `--smoke` to prepare only the smoke checkpoint. These actions do not start a service or run generation, and optional workflow assets are not prerequisites for service readiness.

Stop running launcher instances and prepare the checkpoint before running the full trial.

```bash
python3 scripts/check_comfyui.py --prepare
python3 scripts/upgrade_runtime.py comfyui --resume <key>
python3 scripts/install.py install
python3 scripts/upgrade_runtime.py comfyui --adopt <key>
```

The full trial verifies and mounts the same shared smoke checkpoint read-only and runs cold and warm generation. It recreates the candidate server and checks that the uploaded input, saved workflow, and generated images remain readable. Trial data, logs, and the acceptance receipt are under `<data root>/comfyui-trials/`; the server cannot write to your live ComfyUI data. Only a completed, matching trial can be adopted. Adoption backs up the live `user/` directory under `<data root>/comfyui-backups/`. Do not start another ComfyUI instance while adopting.

Use `python3 scripts/upgrade_runtime.py comfyui --delete <key>` to discard an unpublished trial or roll back a local adoption. Stop any candidate instances first. Rollback restores the runtime selection, not the user-data backup; restore that backup separately if needed. Live checkpoints, inputs, outputs, and workflows are not removed.

## Workstation acceptance

Run the [setup checks](../../recipes/comfyui/setup.md#check-generation) on each GPU and record the results.

1. Save the image ID from the build or instance `facts.json`, plus the Torch/HIP versions, device name, attention backend and dynamic VRAM status from `server.log`. Confirm the browser opens on `http://127.0.0.1:8188/` and `--service-only` identifies the discrete GPU before preparing the checkpoint.
2. Prepare the checkpoint and run the check against a freshly started, idle server. The [native API graph](../../runtimes/comfyui/workflows/smoke.json) samples with `KSampler`, decodes with `VAEDecode`, and persists with `SaveImage`. Seeds `42101` (cold) and `42102` (warm) force sampling and decode on both runs. Record the separate elapsed times, reported 512 × 512 PNG paths, and any memory warnings or tiled VAE fallback from `server.log`.
3. Upload an input in the browser (for example through a Load Image node) and save a named workflow. Stop and recreate the container:

   ```bash
   llm-recipes stop comfyui
   llm-recipes start comfyui --detach
   python3 scripts/check_comfyui.py --service-only
   ```

   Open the saved workflow and uploaded input in the browser. Verify that both PNG files still open from their reported host paths. Record the persistence result with the build and generation evidence in the experiment report.

### RX 9070 XT generation result

The pinned ComfyUI 0.46.0 image `sha256:5c648912d363167e26ccb88d210ace49f882e946bc1e9f7aaefe8b8c87ae7c41` ran on the discrete Radeon RX 9070 XT (`gfx1201`) with Torch `2.15.0+rocm10.2.0` and HIP `7.17.26434` on 2026-11-28. The server log reported PyTorch attention, including in the VAE, and DynamicVRAM enabled. Neither job logged a tiled VAE fallback or an out-of-memory warning.

| Run | Seed | Elapsed | Verified host output |
| --- | --- | --- | --- |
| Cold | `42101` | 2.51 s | `output/smoke/check_00001_.png`, 512 × 512 |
| Warm | `42102` | 1.00 s | `output/smoke/check_00002_.png`, 512 × 512 |

Elapsed time is measured by the acceptance command from submission through the completed history response. The output paths are relative to the recipe's data folder.

The same image started again after the container was recreated. The saved workflow reopened with its uploaded input in the browser, and both original PNG files still passed the 512 × 512 image check on the host.

---

[All recipes](../../README.md) · [Launcher](../launcher.md) · [Authoring](../authoring.md)
