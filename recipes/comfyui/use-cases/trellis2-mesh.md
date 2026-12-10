# Generate a mesh with TRELLIS.2

Start with a single, centered image of a figurine on a plain background. The bundled **Pixal3D & TRELLIS.2: Image to Model** template can export a textured asset or, with one extra output node, the shape alone for printing. This graph still needs a workstation test on the target GPU. [Upstream workflow guide](https://docs.comfy.org/tutorials/3d/trellis2)

## Open the workflow

1. With the [service running](../setup.md), open <http://127.0.0.1:8188/> and search **Templates** for **Pixal3D & TRELLIS.2: Image to Model**. If needed, download the JSON and drag it onto the canvas. [Pinned workflow JSON](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/85984c2b1ee8c0aa39179bf122a7d01fa1b21c09/templates/3d_pixal3d_trellis2_image_to_model.json)
2. Follow the [restore instructions](../setup.md#restore-locked-assets) with the [workflow lock](../config/workflows/trellis2.lock.json), or use the optional preparation command below. The full template references both diffusion models and about **14.16 GiB of weights on disk**. The node switch selects which model runs.
3. In **Load Image**, upload your reference. Set **Boolean (Switch to Trellis2)** to **true**. Its default is **false**, which selects Pixal3D. Save a copy of the workflow with a recognizable name.

### Optional model preparation

To prepare all seven files in one go, run this from the repository checkout, then start ComfyUI to make the assets available.

```bash
python3 scripts/prepare_comfyui_models.py trellis2
```

| ComfyUI model category | Files in the bundled template |
| --- | --- |
| `diffusion_models/` | `trellis_2_int8_convrot.safetensors`, `pixal3d_int8_convrot.safetensors` |
| `vae/` | `trellis_2_shape_vae_bf16.safetensors`, `trellis_2_texture_vae_bf16.safetensors` |
| `clip_vision/` | `dino_v3_L_naf_fp32.safetensors` |
| `background_removal/` | `birefnet.safetensors` |
| `geometry_estimation/` | `moge_2_vitl_normal_fp16.safetensors` |

## Export geometry for printing

1. Double-click an empty spot on the canvas, search for **Save 3D Model** (`SaveGLB`), and add it. Connect the **mesh** output of **Trellis2 VAE Decode Shape** to the new node’s **mesh** input. Set its filename prefix to `3d/trellis-print`.
2. Select just the new output node and click the play button on its selection toolbar (**Queue Selected Output Nodes**). This queues the shape and its dependencies and skips texture generation and baking. To generate the full textured asset instead, use the original template and click **Run**.
3. For the shape-only run, open `<data root>/recipes/comfyui/output/3d/` in your file manager and look for `trellis-print_*.glb`. Inspect the back, thin parts, and openings. The decoded mesh may have open surfaces. Follow the [Blender and slicer steps](image-to-print.md#prepare-a-print) to check the geometry at the intended print size.

For a comparison with Hunyuan3D, use the same input image, print height, and slicer profile. Record generation time, any repairs, and whether openings and fine features survive slicing.

---

[ComfyUI recipe](../recipe.md) · [Build and run](../setup.md)
