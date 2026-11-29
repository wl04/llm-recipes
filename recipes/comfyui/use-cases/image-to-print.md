# Turn a reference image into a printable figurine

Use **HY 3D 2.1** to generate an untextured mesh from a single image. The native ComfyUI graph produces a GLB file. Blender and your slicer handle mesh repair, physical scale, and print preparation. A figurine with a broad base and a clear silhouette makes a good first subject. Single-view generation infers the hidden surfaces, so inspect the back before printing.

**Hardware and validation.** Tencent reports 10 GB VRAM for shape generation in its implementation. This makes the shape workflow a candidate for the 16 GB RX 9070 XT. The recipe’s workstation check covers image generation; mesh generation and a physical print still need verification. For an object you can photograph from several angles, the native **Hunyuan3D-2mv** workflow takes front, left, back, and right views to constrain the geometry. It uses a different checkpoint. [Tencent requirements](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1#readme) · [ComfyUI workflow comparison](https://docs.comfy.org/tutorials/3d/hunyuan3D-2)

## Prepare the checkpoint

Use the existing [ComfyUI setup](../setup.md). The 3D workflow needs one separate checkpoint (7.37 GB). Review Tencent’s license before downloading or sharing outputs. Its territorial grant excludes the EU, UK, and South Korea. [Model card](https://huggingface.co/Comfy-Org/Hunyuan-3D-2.1/tree/d28dcff0eb85a3740955e24cb1d53def66591278) · [Model license](https://huggingface.co/tencent/Hunyuan3D-2.1/blob/main/LICENSE)

Run this on the host. If you started ComfyUI with `--models`, use that same data root. The command verifies an existing file, resumes an interrupted download, and publishes the checkpoint only after verification.

```bash
(
  set -eu
  data_root="${LLM_RECIPES_HOME:-$HOME/llm-recipes}"
  checkpoints="$data_root/recipes/comfyui/models/checkpoints"
  name=hunyuan_3d_v2.1.safetensors
  revision=d28dcff0eb85a3740955e24cb1d53def66591278
  sha256=5f21e98a6cb99b13b5e224abaee33929570fff7af2b6a0060001559a04ba9d72
  mkdir -p "$checkpoints"
  cd "$checkpoints"
  if [ -f "$name" ]; then
    printf '%s  %s\n' "$sha256" "$name" | sha256sum --check
  else
    curl --fail --location --retry 3 --continue-at - --output "$name.part" \
      "https://huggingface.co/Comfy-Org/Hunyuan-3D-2.1/resolve/$revision/$name"
    printf '%s  %s\n' "$sha256" "$name.part" | sha256sum --check
    mv -- "$name.part" "$name"
  fi
)
```

## Generate the mesh

1. Open <http://127.0.0.1:8188/> and choose **Templates → HY 3D 2.1**. You can also download the workflow JSON and drag it onto the canvas. The template and example image below match the runtime’s pinned template package. [Workflow JSON](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/85984c2b1ee8c0aa39179bf122a7d01fa1b21c09/templates/3d_hunyuan3d-v2.1.json) · [Example input PNG](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/85984c2b1ee8c0aa39179bf122a7d01fa1b21c09/input/3d_hunyuan3d-v2.1_input_image.png)
2. Upload the example PNG through **Load Image** for the first run. For your own subject, use a centered, unobstructed three-quarter view with the entire object in frame and a clean background. Select `hunyuan_3d_v2.1.safetensors` as the checkpoint. If it is missing from the list, refresh the model list after the host download finishes.
3. Keep the template defaults for the first run (30 steps, CFG 5, Euler, 4,096 latent tokens and surface net). Click **Run**. With the shipped **Save 3D Model** prefix `3d/ComfyUI`, look under `<data root>/recipes/comfyui/output/3d/` for `ComfyUI_*.glb`. Check the queue error and `llm-recipes logs comfyui` if the job finishes without a mesh.

## Prepare a print

1. In Blender, import the GLB using **File → Import → glTF 2.0**. Orbit the mesh and inspect the back, underside, and thin features. Remove floating fragments. Use Blender’s **3D Print Toolbox** or your slicer’s mesh checks to find open boundaries and non-manifold edges. Inspect any automatic repairs for lost detail.
2. Select just the intended mesh and export it as STL. Import the STL into your slicer, choose millimetres, and set a target height with uniform scaling (for example, 60 mm). Verify the displayed dimensions, orient a stable face on the bed, and check wall thickness against your printer profile.
3. Slice and inspect the layer preview, especially the first layer, narrow features, and unsupported islands. Adjust orientation or supports and re-slice. Save the slicer project as 3MF to retain the size, orientation, and support settings.

For a result worth sharing, record the input, workflow revision, actual seed, elapsed generation time, target dimensions, and repairs. Distinguish **mesh generated**, **slicer preview checked**, and **physically printed**. A photo at the chosen scale can show defects that a shaded preview hides.

---

[ComfyUI recipe](../recipe.md) · [Build and run](../setup.md)
