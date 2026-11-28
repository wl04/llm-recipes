# ComfyUI runtime on the Radeon RX 9070 XT

Build one shared ComfyUI runtime for the Ubuntu workstation with a 16 GB RX 9070 XT (`gfx1201`), an integrated Radeon GPU, and 64 GB of RAM. The first milestone is a browser-accessible service that runs a native GPU workflow through image decode and saves a PNG that survives container removal. Image, video, and mesh recipes can then share the verified runtime.

## Build inputs

| Input | Proposed pin |
| --- | --- |
| AMD PyTorch image | `rocm/pytorch:rocm10.2.0_ubuntu24.04_py3.12_pytorch_release_2.15.0` |
| Base digest | `sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1` |
| Python and PyTorch | Python 3.12 and `torch==2.15.0+rocm10.2.0` from the AMD image |
| ComfyUI | `v0.46.0` at `a277b5bf213e8a44fa34817b7770b54f86ef4cea` |

The workstation has exercised this AMD base with ExLlama. ComfyUI needs its own on-device check. The upstream release probes attention support on `gfx1201` and checks the HIP version before enabling dynamic VRAM management. Start with those upstream defaults and record which paths initialize. [Existing base lock](../../runtimes/exllamav3-tabbyapi/releases/v1.6.7-rocm10.2.0-torch2.15.0-0558956e92e6/container/versions.lock.json) · [ComfyUI release](https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.46.0) · [AMD attention probe](https://github.com/Comfy-Org/ComfyUI/blob/v0.46.0/comfy/model_management.py#L479-L540) · [Dynamic VRAM initialization](https://github.com/Comfy-Org/ComfyUI/blob/v0.46.0/main.py#L282-L322)

## Implementation

1. **Build and verify the image.** Create `runtimes/comfyui/` using the repository’s runtime descriptor and versioned build-lock conventions. Build directly from the AMD digest. Pin the ComfyUI source archive and lock its Python dependencies, preserving AMD’s Torch and matching torchvision packages. Verify the installed versions, imports, and HIP tensor execution on the discrete GPU. Keep the build free of model downloads and third-party nodes. [Upstream requirements](https://github.com/Comfy-Org/ComfyUI/blob/v0.46.0/requirements.txt)
2. **Connect the launcher.** Add a ComfyUI adapter and a minimal launch manifest discoverable by the installed CLI and TUI. Reuse the Docker lifecycle, GPU device permissions, logs, and port override. Show the ComfyUI browser address and only the controls the adapter supports. Start the server with `--listen 0.0.0.0 --port 8188` inside the container and publish to host loopback. Mount external models read-only and persist inputs, outputs, and saved user workflows under the host data root. Keep doctor read-only. [Launcher conventions](../project-instructions.md#launcher-conventions)
3. **Provide one repeatable acceptance command.** Include a small native API workflow that samples, decodes, and saves an image. Pin its external checkpoint by revision and checksum and document the explicit preparation command. Have the check submit the graph to `POST /prompt`, wait with a timeout for its job in `/history/{prompt_id}`, and report the saved file or node error. Allow the image and service checks to run before the checkpoint is prepared. [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes)

## Acceptance on the workstation

- Start via the installed launcher, open the browser UI, and confirm that `/system_stats` and the startup log identify the RX 9070 XT. Capture the image ID, Torch and HIP versions, attention backend, and dynamic VRAM status.
- Submit one cold job and one warm job using two predefined seeds. Verify both jobs execute sampling and decode, produce readable PNG files with the expected dimensions, and report their elapsed times separately. An identical graph can reuse cached nodes. An Ubuntu RX 9070 XT owner observed a costly tiled VAE fallback after sampling, so retain any decode or memory warnings with the result. [Upstream execution behavior](https://github.com/Comfy-Org/ComfyUI/blob/v0.46.0/README.md#notes) · [RX 9070 XT decode report](https://www.reddit.com/r/comfyui/comments/1jaome4/)
- Stop and recreate the container. Verify the PNG files, uploaded input, and saved workflow remain accessible. In the runtime guide, record the tested pins, graph, seeds, timings, output dimensions, and any fallback observed. Publish the runtime as tested once this check passes on the target GPU.
