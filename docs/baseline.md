# Baseline runner

## Run a baseline

Use a recipe ID from `llm-recipes list`. For example, to measure the ExLlamaV3 recipe:

```bash
llm-recipes-baseline run qwen3.8-27b-exl3
```

For a container recipe, stop other launcher instances and free the GPU first. The runner starts the server with the recipe defaults and stops it after the run. For a desktop recipe, load the model and start its API server first. The runner prompts for the connection and process details.

Managed runs measure the PCI device matching the runtime's locked GPU architecture. With GPU telemetry enabled, a missing or ambiguous match fails preflight rather than attributing the run to the wrong card. For an attached desktop server, pass `--gpu-pci <address>` when it uses a different card from the AMD GPU with the most VRAM.

Managed runs ask for sudo credentials up front and renew the ticket without prompting while the suite runs. If cleanup cannot use sudo, the runner keeps the measurements and reports the container ID and manual stop command.

Results go to `~/llm-recipes/baselines/<recipe>/<date-time>/` by default. Ctrl+C keeps partial results. Use `llm-recipes-baseline run --help` for options.

To test a candidate worktree, run its script from the worktree root. For all checkout commands below, use Python 3.14 or later with the project dependencies available to `python3`. If you installed them in the repository virtual environment, activate it once with `source .venv/bin/activate`. [Development environment](project-instructions.md#development-dependencies-and-checks)

```bash
python3 scripts/run_baseline.py run qwen3.8-27b-exl3
```

## What a run measures

The suite checks text, tool calls and vision, then measures sustained coding output, uncached prompts from 8K to 120K tokens where context permits, conversation cache reuse, and a separate reasoning request. Performance cases request thinking off. Use `--request-extra` to override request settings. Coding throughput measures how quickly the model writes a response. Code correctness is unscored.

For comparisons, check the recorded GPU and memory as well as the suite version, Python version, model settings and replay tier. To compare hardware, hold the other variables fixed; to compare software, use the same hardware. The long prompts use the running interpreter’s standard-library source. Suite v3 tests conversation reuse at 64K when possible, then falls back to 32K or a short conversation.

## Reading results

Open `summary.md` for the checks, per-case medians and ranges, and resource use. `results.json` records measurements and request policy, not a complete snapshot of runtime settings. The run directory also contains individual requests and resource samples. For managed Strata runs, check `server-logs/engine.log` for the KV residency and expert cache size the engine reports at startup; the experiment profile lists the configured KV window.

- **First output** measures time to the first streamed output. **First visible text** shows when the user sees an answer after any reasoning.
- **Decode speed** measures output tokens per second after the first output. **Cached input** shows how much of the prompt the server reports reusing.
- **Memory** is sampled during requests. The RAM column shows system-wide use and the VRAM column shows device use. Brief peaks can fall between samples.

To rebuild a summary, pass the output directory printed by the runner to `python3 scripts/run_baseline.py render`.

## Import a baseline run

A successful run prints the complete import command with its output directory. Copy it into the checkout whose recipe and runtime match the run.

This creates the numbered experiment, writes its profile and results, and updates the recipe index. Add `--suffix <slug>` to distinguish a configuration variant. If you edit the profile afterward, run `python3 scripts/generate_configurations.py`. Verify with `bash scripts/check.sh` before committing. [Experiment authoring guide](authoring.md)

For a run recorded under a legacy Qwen ID, run the importer from the **canonical destination checkout**, passing a separate checkout containing the original ID and configuration. Use the revision recorded in the run; if the source was dirty, the matching local files are needed too. For example:

```bash
git worktree add --detach ../llm-recipes-run-source <recorded-commit>
python3 scripts/run_baseline.py import <run-dir> --source-checkout ../llm-recipes-run-source
```

The importer checks recorded configuration hashes against those original files, copies `results.json` unchanged, and assigns the next experiment number in the canonical recipe. `session --create` and `session --experiment` accept the same option for legacy `facts.json`. Pass the original **instance** name to locate its logs.

## Report a coding session

The instance name locates logs. The `recipe` in the instance’s `facts.json` selects the recipe directory for `--create`.

For an ExLlamaV3 instance launched with its default name, run `python3 scripts/run_baseline.py session qwen3.8-27b-exl3`. To save a coding session as a recipe experiment, run these commands from the repository root and choose a slug for the workload.

```bash
python3 scripts/run_baseline.py session qwen3.8-27b-exl3 --create coding-session
python3 scripts/generate_configurations.py
```

Add workload and observations to `summary.md` outside the generated sections. Use `--logs <directory>` to read external logs or `--experiment <folder>` to update an existing experiment. Time filters require timestamped logs.

---

[All recipes](../README.md) · [Authoring](authoring.md) · [Launcher](launcher.md)
