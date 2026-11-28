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

[Storage, exact pins, and workstation acceptance](../../docs/runtimes/comfyui.md) · [Recipe](recipe.md)
