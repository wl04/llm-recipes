# Turn a reference image into a printable figurine

Use **HY 3D 2.1** to generate an untextured mesh from a single image. The native ComfyUI graph produces a GLB file. Blender and your slicer handle mesh repair, physical scale, and print preparation. A figurine with a broad base and a clear silhouette makes a good first subject. Single-view generation infers the hidden surfaces, so inspect the back before printing.

**Hardware and validation.** Tencent reports 10 GB VRAM for shape generation in its implementation. This makes the shape workflow a candidate for the RX 9070 XT with 16 GB VRAM. The recipe’s workstation check covers image generation; mesh generation and a physical print still need verification. For an object you can photograph from several angles, the native **Hunyuan3D-2mv** workflow takes front, left, back, and right views to constrain the geometry. It uses a different checkpoint. [Tencent requirements](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1#readme) · [ComfyUI workflow comparison](https://docs.comfy.org/tutorials/3d/hunyuan3D-2)

## Generate the mesh

1. With the [ComfyUI service running](../setup.md), open <http://127.0.0.1:8188/> and choose **Templates → HY 3D 2.1**. You can also drag the pinned workflow JSON onto the canvas. [Workflow JSON](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/85984c2b1ee8c0aa39179bf122a7d01fa1b21c09/templates/3d_hunyuan3d-v2.1.json) · [Example input PNG](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/85984c2b1ee8c0aa39179bf122a7d01fa1b21c09/input/3d_hunyuan3d-v2.1_input_image.png)
2. If you haven’t used the optional preparation command below, in **Missing Models** download `hunyuan_3d_v2.1.safetensors` (6.86 GiB). Place it in the host’s `models/checkpoints/` folder and refresh the model list. [Model folder instructions](../recipe.md#add-models-from-the-browser) · [Pinned checkpoint download](https://huggingface.co/Comfy-Org/Hunyuan-3D-2.1/resolve/d28dcff0eb85a3740955e24cb1d53def66591278/hunyuan_3d_v2.1.safetensors) · [Tencent license (territory excludes the EU, UK, and South Korea)](https://huggingface.co/tencent/Hunyuan3D-2.1/blob/main/LICENSE)
3. Upload the example PNG through **Load Image** for the first run. For your own subject, use a centered, unobstructed three-quarter view with the entire object in frame and a clean background. Select `hunyuan_3d_v2.1.safetensors` as the checkpoint.
4. Keep the template defaults for the first run (30 steps, CFG 5, Euler, 4,096 latent tokens and surface net). Click **Run**. With the shipped **Save 3D Model** prefix `3d/ComfyUI`, look under `<data root>/recipes/comfyui/output/3d/` for `ComfyUI_*.glb`. If the job fails, open the error details in the queue to find the affected node.

### Optional model preparation

From the repository checkout, prepare the same checkpoint in the host model folder. You can then refresh the model list and continue in the UI.

```bash
python3 scripts/prepare_comfyui_models.py hunyuan3d-2.1
```

## Prepare a print

1. In Blender, import the GLB using **File → Import → glTF 2.0**. Orbit the mesh and inspect the back, underside, and thin features. Remove floating fragments. Use Blender’s **3D Print Toolbox** or your slicer’s mesh checks to find open boundaries and non-manifold edges. Inspect any automatic repairs for lost detail.
2. Select just the intended mesh and export it as STL. Import the STL into your slicer, choose millimetres, and set a target height with uniform scaling (for example, 60 mm). Verify the displayed dimensions, orient a stable face on the bed, and check wall thickness against your printer profile.
3. Slice and inspect the layer preview, especially the first layer, narrow features, and unsupported islands. Adjust orientation or supports and re-slice. Save the slicer project as 3MF to retain the size, orientation, and support settings.

For a result worth sharing, record the input, workflow revision, actual seed, elapsed generation time, target dimensions, and repairs. Distinguish **mesh generated**, **slicer preview checked**, and **physically printed**. A photo at the chosen scale can show defects that a shaded preview hides.

---

[ComfyUI recipe](../recipe.md) · [Build and run](../setup.md)
