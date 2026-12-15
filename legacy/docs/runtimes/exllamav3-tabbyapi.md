# ExLlamaV3 / TabbyAPI runtime

The shared runtime builds ExLlamaV3 against AMD's ROCm/PyTorch image and serves through TabbyAPI. Preparation, serving and the image check require exactly one visible GPU matching the build lock's `gpu_arch` (`gfx1201`). A matching architecture is not a model-loading or generation test; run the recipe checks on each new card. Recipes provide target/draft locks, conversion options, native TabbyAPI settings, and Pi metadata.

## Build and check

To test a newer engine or ROCm image, follow [Upgrade a container runtime](../launcher.md#upgrade-a-container-runtime).

Use the pinned build command in the recipe setup on Ubuntu x86_64 with Docker and working AMD `/dev/kfd` and `/dev/dri` devices. Lower `--max-jobs` if compiler memory use is excessive. The image check verifies engine imports and GPU matrix multiplication.
`--check` does not load a model.

The recipe’s `config/launch.json` selects a release under [the runtime’s release directory](../../runtimes/exllamav3-tabbyapi/releases). Its `runtime.json` names the image, and `container/versions.lock.json` pins the AMD image digest, engine and API server revisions, and source archive hashes. Run `llm-recipes list` to see the selected image, including local trials.

The base image supplies Torch, the ROCm SDK, and Triton. The [dependency overlay](../../runtimes/exllamav3-tabbyapi/container/requirements.lock) pins the remaining Python packages with hashes. ExLlamaV3 compiles against the base image’s Torch with build isolation disabled. Source licenses are under `/opt/src`. Serving and draft conversion verify the image’s build lock against the selected release.

For a separate image, pass `--tag candidate` to the builder. Use `--runtime-image llm-recipes/exl3-rdna4:candidate` with the launcher or baseline and set `LLM_RECIPES_RUNTIME_IMAGE=llm-recipes/exl3-rdna4:candidate` for the preparation commands. Give a different build lock its own release key and image tag. Downloads are shared between builds of the recipe.

## Preparation

Use `llm-recipes prepare <recipe> --dry-run` to preview missing files and conversion. Run Prepare without `--dry-run` to approve the displayed work. The recipe model lock defines downloads, directory names, and conversion arguments.

For low-level preparation, `prepare-models.sh` requires `download --approved-files` followed by the reviewed `bundle-id/filename` paths. Pass `--approved-files` with no paths for offline verification only. Use `--no-draft` before `--approved-files` for target-only verification. `quantize-draft` is offline and cannot download source files.

The host wrapper uses the installed or checkout `.venv` interpreter when available, with `python3` as a fallback. `LLM_RECIPES_PYTHON` explicitly selects the host interpreter; the upgrader passes its own interpreter through this variable. The container uses the selected image's `python3`.

An optional third argument selects the data root (`~/llm-recipes` by default, overridable with `LLM_RECIPES_HOME`), the same directory `--models` uses. The lock's target and original draft `directory` fields identify shared bundles under `<data-root>/models/<model-id>/`. For the shipped Qwen3.8 recipe, restore the target to `<data-root>/models/qwen3.8-27b-exl3-3bpw/` and the original draft, if needed, to `<data-root>/models/qwen3.8-27b-dflash2-source/`. See the [exact file list and verification commands](../../recipes/tabbyapi-qwen3.8-27b-exl3/setup.md#restore-a-backed-up-model-bundle).

Preparation coordinates writers at the data root. Download approval binds the exact model lock as well as the missing paths. `download` first verifies present files against the lock's revision-pinned sizes and Git blob or LFS digests, then fetches only approved missing files to staging. It publishes verified files without replacing existing files. A complete restored bundle does not require a Hub request or a marker inside the source directory. `download --no-draft` verifies only the target; a verified converted draft also makes the original draft unnecessary. Verification evidence is stored under `<data-root>/recipes/<recipe-id>/prepared/exl3-source/` and bound to the lock and current filesystem metadata.

Quantization and offline trials mount the shared sources read-only. Conversion uses owned `.<converted-directory>.partial` staging beside its destination. A retry restarts matching owned staging; unowned partials and incompatible existing output or work directories are preserved and rejected. Only validated output is published, and successful publication removes converter intermediates. Converted drafts record their target and source locks, build pins, conversion arguments, and file inventory. The result lives under `<data-root>/recipes/<recipe-id>/prepared/<release-key>/<converted-directory>/` (`base` for the unversioned runtime); the original draft stays in its source bundle.

Test an upgrade against the installed target and converted draft with `python3 scripts/upgrade_runtime.py exllamav3-tabbyapi`. If the draft source lock, target compatibility, and conversion settings match, the candidate can use the verified EXL3 files without the original draft. If conversion settings change, have the locked original draft available locally.

The upgrader loads each candidate with the recipe defaults and checks short text generation. When all pass, choose the printed adopt or discard command. Run the optional baseline to measure DFlash2 acceptance or check vision and long-context behavior. See [Upgrade a container runtime](../launcher.md#upgrade-a-container-runtime).

## Serving

The [launcher](../launcher.md#shared-runtimes) mounts shared sources and derived outputs read-only and invokes the serving helper. Source receipts must match the locked bundle and its file sizes and timestamps; startup does not rehash weights. For converted drafts, startup rejects size or modification-time changes; an explicit trial `--verify` rehashes files even when timestamps match.

The helper validates `config/tabby.yml` against the pinned TabbyAPI schema, verifies model preparation metadata and image pins, selects the GPU before HIP initialization, and starts TabbyAPI in a temporary writable directory. That directory's `logs` entry points to `/logs`. TabbyAPI rotates file logs at 20 MB, compresses them, and retains them for one week by default; native logging settings control retention.

`--vision on|off` selects GPU-resident vision, `--draft on|off` controls the configured draft, and `--context` sets sequence and cache capacity. Native sampling values remain in the recipe. Entries with `force: false` supply defaults; explicit request values take precedence. The default host API port is 5000; the UI is `/ui/` and status is `/ui/status`. With admin access, select a running request or one of the last 20 completed requests to inspect its prompt and generated text. [TabbyAPI status page](https://github.com/theroyallab/tabbyAPI/blob/8f92fac5d9307bf1e09668c3715b32ff46ad0333/docs/03.-Usage.md#status-page)

## Baseline and clients

Run the baseline command from the recipe’s setup guide. The runner selects the target named in `tabby.yml` because `/v1/models` can also list other local model directories. It sends `chat_template_kwargs.enable_thinking: false` for the performance and functional cases and `true` for the reasoning case. The [baseline guide](../baseline.md#what-a-run-measures) covers overrides.

Streamed usage supplies cached-token counts. The runner counts prompts through `/v1/token/encode`, which applies the chat template and omits the final assistant prefix. Prefill and draft acceptance come from the server log.

Use [Pi setup](../clients/pi.md) and the recipe's provider configuration.

---

[All recipes](../../README.md) · [Launcher](../launcher.md) · [Authoring](../authoring.md)
