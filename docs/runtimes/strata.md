# Strata runtime

Strata serves GGUF models through its own API on Ubuntu x86_64 with Docker and a gfx1201 GPU. Start with the setup guide for your model. Each guide gives the commands for its pinned image, weights, and Pi provider.

| Recipe | Setup |
|---|---|
| Unsloth UD-IQ3_XXS | [Build and run](../../recipes/strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs/setup.md) |
| Unsloth UD-IQ4_XS | [Build and run](../../recipes/strata-qwen3.8-flash-next-unsloth-ud-iq4-xs/setup.md) |
| ISTA IQ3_XXS | [Build and run](../../recipes/strata-qwen3.8-flash-next-ista-iq3-xxs/setup.md) |

## Build and check

To test a newer engine or ROCm image, follow [Upgrade a container runtime](../launcher.md#upgrade-a-container-runtime).

Docker needs access to `/dev/kfd` and `/dev/dri`. The recipe's build command reads its selected release lock and checks binary startup, API imports and a HIP kernel. If the compiler runs short of RAM, add `--max-jobs 2`.
`--check` does not load a model.

The builder chooses the source layout from the runtime lock. CMake uses the physical upstream directories; `/opt/src/strata` is the runtime path. Vision configures before the HIP engine build, so an unsupported source layout or missing CMake dependency fails before compilation.

## Preparation

The data root defaults to `~/llm-recipes`. Set `LLM_RECIPES_HOME` before preparation and launch to use another location. Preparation downloads the pinned GGUF shards into `recipes/<recipe>/models/` and verifies their size and SHA-256. If a matching file exists in the data root’s recipe or projector directories, preparation reuses it automatically by hard link, reflink or copy. Recipes using the same pinned checkpoint share the verified BF16 MTP source under `.cache/strata/mtp/<repository>/<revision>/`.

The Qwen3.8-Flash-Next recipes serve the same Q8_0 CPU projector under `<data root>/projectors/`. Preparation builds the quantizer from the image's pinned llama.cpp source on first use and checks the output against the model lock. It can add the projector to an existing preparation without repacking the model or regenerating MTP. The pinned BF16 source lives beside Q8_0 in `projectors/`.

The Unsloth recipes convert small tensors to BF16 and retain the experts’ published formats. Each recipe keeps its generated pack, tokenizer, Q2_0 draft and receipt in `recipes/<recipe>/prepared/<version>/`. Repeating preparation reuses a completed matching receipt and resumes partial downloads.

## Serving

The default API endpoint is `http://127.0.0.1:8080/v1`. After a detached start, this command waits for model readiness.

```bash
curl --retry 90 --retry-delay 2 --retry-all-errors -fsS http://127.0.0.1:8080/health
```

The Unsloth recipes set `STRATA_ROUTE_TAIL_SKIP=0` to include all routed experts during draft verification, including GPU cache misses.

The server publishes its API on loopback. `server.log` contains API output and `engine.log` contains engine and vision diagnostics. Both survive container removal under `<data root>/logs/<instance>/`. Baseline runs keep their own logs in the run directory. See the [launcher controls](../launcher.md#foreground-and-background-execution) and [baseline guide](../baseline.md).

ISTA and Unsloth both request `--resident-experts` to keep experts outside the GPU cache in host RAM when they fit. Both use automatic KV fitting. Strata keeps the full KV cache in VRAM when possible and can reduce the GPU-resident window at startup while preserving the configured context length.

To pin 40,960 tokens, set `"user_args": ["--kv-resident", "40960"]` in the recipe’s `config/strata.json`. If `user_args` already exists, append the flag and value to it. Remove the pair to restore automatic fitting. For the installed launcher, stop running recipe instances, run `python3 scripts/install.py install` from the edited checkout, then start the recipe again.

## Upgrade Strata

For a release already selected on `main`, pull and reinstall with serving instances stopped. If you already prepared that build on this machine, you can start the recipe immediately. For a fresh machine, follow the recipe setup above.

```bash
git pull --ff-only
python3 scripts/install.py install
```

To test the latest stable release for all installed Strata recipes, run this from the main checkout with the GPU free. Pass a recipe ID to test a single recipe.

```bash
python3 scripts/upgrade_runtime.py strata
```

The published GGUFs and the verified Q8_0 projector stay at their original paths. The candidate can reuse the projector without its BF16 source. ISTA and Unsloth retain separate target packs; recipes with the same MTP inputs can share the runtime payloads. The upgrader only needs source tensors or conversion intermediates for stages that cannot reuse a serving artifact.

The upgrader tests a short text generation on each candidate with its recipe defaults. When all pass, choose the printed adopt or discard command. The per-recipe baselines are optional; use them to check changes in MTP acceptance, CPU vision, or long-context behavior. Follow the [launcher guide](../launcher.md#upgrade-a-container-runtime) to resume, adopt, or roll back. Use `scripts/upgrade_strata.py` with its original tag and configuration to manage trials created by that entry point.

---

[All recipes](../../README.md) · [Launcher](../launcher.md) · [Authoring](../authoring.md)
