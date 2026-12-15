```text
██╗     ██╗     ███╗   ███╗    ██████╗ ███████╗ ██████╗██╗██████╗ ███████╗███████╗
██║     ██║     ████╗ ████║    ██╔══██╗██╔════╝██╔════╝██║██╔══██╗██╔════╝██╔════╝
██║     ██║     ██╔████╔██║    ██████╔╝█████╗  ██║     ██║██████╔╝█████╗  ███████╗
██║     ██║     ██║╚██╔╝██║    ██╔══██╗██╔══╝  ██║     ██║██╔═══╝ ██╔══╝  ╚════██║
███████╗███████╗██║ ╚═╝ ██║    ██║  ██║███████╗╚██████╗██║██║     ███████╗███████║
╚══════╝╚══════╝╚═╝     ╚═╝    ╚═╝  ╚═╝╚══════╝ ╚═════╝╚═╝╚═╝     ╚══════╝╚══════╝
```

Recipes and experiment results for model services managed by the launcher on my own hardware. Each experiment records the model, inference settings, hardware and software, performance, memory usage, and practical observations.

[![Static and unit checks](https://github.com/wl04/llm-recipes/actions/workflows/check.yml/badge.svg)](https://github.com/wl04/llm-recipes/actions/workflows/check.yml)
[![Python: 3.14+](https://img.shields.io/badge/python-3.14+-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## Quick start

Container serving needs Docker, Python 3.14 or later, and `sudo` for container access. The AMD container builds target `gfx1201`; see each runtime guide for its device checks. Each experiment records the GPU it actually ran on.

The launcher uses [service-first recipe identifiers](docs/launcher.md#recipe-identifiers). It does not rename existing model or baseline folders.

1. Install the `llm-recipes` command from a checkout using the command below. This project does not ship a Python distribution; `pip install .` is not supported. The installer copies a runtime snapshot to `~/.llm-recipes` and symlinks shims into `~/.local/bin`; keep that directory on `PATH`. The installer requests sudo credentials to check for running containers; file installation runs as your regular user. Re-run the same command after updating the repository.

   ```bash
   git clone https://github.com/wl04/llm-recipes.git "$HOME/llm-recipes-src"
   cd "$HOME/llm-recipes-src"
   python3 scripts/install.py install
   llm-recipes list
   ```

2. Open the chosen recipe's `setup.md` (table below). It covers building the container image and preparing model weights — multi-gigabyte downloads with tens of gigabytes of free disk. Model files live under the data root (`~/llm-recipes` by default), either in `models/` for shared inputs or in `recipes/<recipe-id>/` for recipe-owned outputs. For downloads with an expected SHA-256, the preparers can reuse matching files from other recipes or shared projectors in the same data root.

3. Serve the prepared model on localhost. This example uses the ExLlamaV3 recipe.

   ```bash
   recipe=tabbyapi-qwen3.8-27b-exl3
   sudo -v
   llm-recipes doctor "$recipe"
   llm-recipes start "$recipe" --detach
   llm-recipes logs "$recipe" --follow
   llm-recipes stop "$recipe"
   ```

   The text-generation API is OpenAI-compatible at `http://127.0.0.1:<port>/v1` (port per recipe: 8080 Strata, 5000 TabbyAPI, 8090 Radiance). Use an OpenAI client or, where the recipe supplies `config/pi.models.json`, [Pi](docs/clients/pi.md).
   [ComfyUI](recipes/comfyui/setup.md) instead serves its browser app at <http://127.0.0.1:8188/> and has a separate image-generation check.

4. For an ExLlamaV3 baseline, run `llm-recipes-baseline run tabbyapi-qwen3.8-27b-exl3`. Published measurements live in each recipe's dated experiment folders.

More detail: [launcher guide](docs/launcher.md) · [machine roots](docs/project-instructions.md#machine-roots) · [baseline contract](docs/baseline.md)

## Launcher

After installation, open `llm-recipes tui`, choose **Prepare** for a recipe, then use **Configure launch → Start**. The **Runtimes** tab previews and builds images independently of recipes. Finished builds show the next step for recipe verification in **Runtimes → Build jobs**. [Dashboard guide](docs/launcher.md#terminal-dashboard)

![Terminal dashboard launch form with context, drafting, vision, and port settings](assets/tui/launch-settings.svg)

## Recipes

| Model | Software | Recipe |
|---|---|---|
| Qwen3.8-27B · 3 bpw EXL3 | TabbyAPI · ExLlamaV3 · ROCm | [Open recipe](recipes/tabbyapi-qwen3.8-27b-exl3/recipe.md) |
| Qwen3.8-Flash-Next · ISTA IQ3_XXS GGUF | Strata · ROCm | [Open recipe](recipes/strata-qwen3.8-flash-next-ista-iq3-xxs/recipe.md) |
| Qwen3.8-Flash-Next · Unsloth UD-IQ3_XXS GGUF | Strata · ROCm | [Open recipe](recipes/strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs/recipe.md) |
| Qwen3.8-Flash-Next · Unsloth UD-IQ4_XS GGUF | Strata · ROCm | [Open recipe](recipes/strata-qwen3.8-flash-next-unsloth-ud-iq4-xs/recipe.md) |
| Qwen4-35B-A3B · IQ4R v4 RAD | Radiance · ROCm (qualification pending) | [Open recipe](recipes/radiance-qwen4-35b-a3b-iq4r-v4/recipe.md) |
| Stable Diffusion v1.5 (smoke workflow) | ComfyUI · ROCm | [Open recipe](recipes/comfyui/recipe.md) |

For example, the same Unsloth recipe has baselines on the [RX 9070 XT (006)](recipes/strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs/006-2026-11-29-baseline/summary.md) and the [Radeon AI PRO R9700 (007)](recipes/strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs/007-2026-12-07-baseline/summary.md).

## Structure

The repository holds the recipes with their results, the shared container runtimes, and the tooling that serves and measures them:

```text
recipes/            # Experiments grouped by model and format
runtimes/           # Shared container runtimes: Dockerfiles, locks, serving scripts
scripts/            # Launcher, baseline harness, installer, and generators
docs/               # Launcher, runtime, baseline, and client guides
templates/          # Scaffolds for new recipes, experiments, and runtimes
assets/             # Screenshots referenced by the guides
tests/              # Documentation checks by default; full suite: bash scripts/check.sh --legacy-tests
```

Each model recipe groups dated experiments across machines. The model and format identify the recipe; hardware belongs to each experiment:

```text
recipes/<recipe-id>/
  recipe.md            # Overview and links to experiments
  NNN-YYYY-MM-DD-description/
    profile.yaml       # Hardware, software, model, and settings
    configuration.md   # Generated from this experiment's profile
    summary.md         # Workload, statistics, and observations
    results.json       # Optional: baseline measurements rendered into summary.md
    session-results.json # Optional: aggregated coding-session activity
    assets/            # Optional screenshots used in the report
```

Container recipes add a setup guide and keep their model-specific configuration; experiments follow the layout above:

```text
recipes/<recipe-id>/
  setup.md             # Model preparation, launch, and client configuration
  config/
    launch.json        # Shared runtime, port, context, drafting, and vision defaults
    <server-config>    # Native serving settings, such as tabby.yml or strata.json
    models.lock.json   # Model revisions, file sizes, and preparation options
    pi.models.json     # Pi provider metadata

runtimes/<runtime>/
  runtime.json         # Adapter, engine, and image reference
  container/           # Dockerfile, dependency locks, build helpers
  scripts/             # Shared preparation, serving, and API checks

docs/runtimes/         # Shared build and operation guides
```

The installed launcher keeps code and machine data outside this checkout:

```text
~/.llm-recipes/        # App snapshot: scripts, runtimes, virtualenv, VERSION
~/llm-recipes/         # Data root: prepared recipes/, baselines/, logs/, .cache/
```

Different models or independently maintained quantizations have separate recipes. Context, sampling, and vision changes are recorded as experiments within the same recipe.

---

[Adding recipes and results](docs/authoring.md) · [Launcher guide](docs/launcher.md) · [Baseline contract](docs/baseline.md) · [Pi setup](docs/clients/pi.md) · [Development](docs/project-instructions.md)
