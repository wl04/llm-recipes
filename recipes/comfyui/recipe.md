# ComfyUI on the Radeon RX 9070 XT

A local ComfyUI browser service for native workflows. The workstation smoke graph uses Stable Diffusion v1.5 to sample, decode, and save a 512 × 512 PNG. The service can start without a checkpoint.

## Use cases

- [Turn a reference image into a printable figurine](use-cases/image-to-print.md) with Hunyuan3D 2.1. Generate the mesh locally, set its physical size, and inspect it in your slicer.
- [Generate a mesh with TRELLIS.2](use-cases/trellis2-mesh.md) using the bundled Pixal3D & TRELLIS.2 template. Export just the geometry for printing or run the full textured workflow.

## Add models from the browser

1. Open the workflow in **Templates**. If it needs weights, open **View details → Missing Models** and click **Download** beside each missing file. In the self-hosted UI this starts a browser download.
2. In your desktop file manager, open `~/llm-recipes/recipes/comfyui/models/`. If you set `LLM_RECIPES_HOME` or launched with `--models`, replace `~/llm-recipes` with that data root. Move each completed download into the subfolder shown by ComfyUI, creating it if needed. Keep the original filename. The running container reads these folders from the host.
3. Click **Refresh** in the missing-models list, or press **R** on the canvas to refresh node definitions. Select the file in its loader if needed. [ComfyUI template and download instructions](https://docs.comfy.org/interface/features/template)

Each use-case guide also includes an optional preparation command. It checks file sizes and SHA-256 hashes, reuses matching files (including browser downloads), and resumes interrupted transfers when the server supports byte ranges. Supply the same `--models` data root used at launch, or set `LLM_RECIPES_HOME`.

---

[Build and run](setup.md) · [Runtime guide](../../docs/runtimes/comfyui.md)
